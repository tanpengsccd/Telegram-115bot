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
  ExternalLink,
  History,
  Trash2,
  RefreshCw,
  DownloadCloud,
  ListTodo,
  Cloud,
  Send,
  KeyRound,
  AlertCircle,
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
} from '@shared/api/client'
import {
  scrollToSettingAnchor,
  type RouteTab,
  type SettingsSection,
  type TaskFilter,
} from '@shared/hooks/useUrlRouter'
import {
  formatSafeErrorCode,
  getPrivacySafeErrorMessage,
  getPrivacySafeMessage,
  maskAccount,
  maskPath,
  maskText,
  maskUid,
  toastPrivacyError,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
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

function getTgStatusVisual(state?: string, botUsername?: string, privacyMode = false) {
  const handle = botUsername
    ? privacyMode
      ? maskAccount(botUsername)
      : botUsername
    : ''
  switch (state) {
    case 'running':
      return {
        label: handle ? `在线 ${handle}` : '在线运行中',
        dot: 'var(--success)',
        fg: 'var(--success)',
        isAlert: false,
      }
    case 'starting':
      return { label: '正在启动', dot: 'var(--info)', fg: 'var(--info)', isAlert: false }
    case 'error':
      return { label: '运行异常', dot: 'var(--danger)', fg: 'var(--danger)', isAlert: true }
    case 'stopped':
      return { label: '已意外停止', dot: 'var(--warning)', fg: 'var(--warning)', isAlert: true }
    case 'unconfigured':
      return { label: '未配置 Token', dot: 'var(--text-muted)', fg: 'var(--text-secondary)', isAlert: false }
    case 'disabled':
      return { label: '已关闭', dot: 'var(--text-muted)', fg: 'var(--text-secondary)', isAlert: false }
    default:
      return { label: '未启用', dot: 'var(--text-muted)', fg: 'var(--text-secondary)', isAlert: false }
  }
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
  const [loading, setLoading] = useState(!initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  // P1-03A: Do not expose stale cached task counts or audit stream before live UID confirmation on this mount
  const [taskCounts, setTaskCounts] = useState<TaskCounts | null>(null)
  const [taskItemCounts, setTaskItemCounts] = useState<TaskItemCounts | null>(null)
  const [ops, setOps] = useState<OperationRecord[]>([])
  const [opsLoading, setOpsLoading] = useState(false)

  // Request sequence & mount guards to prevent unmounted/stale responses from mutating global cacheEpoch
  const mountedRef = useRef(true)
  const statusSeqRef = useRef(0)
  const statusInFlightRef = useRef(false)
  const opsSeqRef = useRef(0)
  const clearOpsSeqRef = useRef(0)
  const tasksSeqRef = useRef(0)
  const internalCacheWriteRef = useRef(false)
  const [statusResolvedThisMount, setStatusResolvedThisMount] = useState(false)
  const [identityConfirmedThisMount, setIdentityConfirmedThisMount] = useState(false)
  const identityConfirmedThisMountRef = useRef(false)
  identityConfirmedThisMountRef.current = identityConfirmedThisMount
  const lastVerifiedScopeRef = useRef<string>('')

  // QR modal state with recursive setTimeout + generation guard
  const [qrOpen, setQrOpen] = useState(false)
  const [qrSession, setQrSession] = useState<QrSession | null>(null)
  const [qrLoading, setQrLoading] = useState(false)
  const [qrError, setQrError] = useState<string | null>(null)
  const pollTimerRef = useRef<number | null>(null)
  const pollGenRef = useRef(0)
  const qrDialogRef = useRef<HTMLDivElement | null>(null)

  // Structured confirmation modals (P1-03A: bind clear-ops confirm dialog to exact live identity snapshot)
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

  const loadTaskSummary = async (
    expectedEpoch?: number,
    expectedScope?: string,
    expectedStatusSeq?: number,
  ) => {
    const startScope = expectedScope ?? getCurrentAccountScope()
    if (!identityConfirmedThisMountRef.current || !isKnownAccountScope(startScope)) {
      return
    }
    const seq = ++tasksSeqRef.current
    const startStatusSeq = expectedStatusSeq ?? statusSeqRef.current
    const startAuthGen = getAuthSessionGen()
    const startEpoch = expectedEpoch ?? getClientCacheEpoch()
    try {
      const res = await api.listTasks('all', { page: 1, pageSize: 20 })
      if (
        !mountedRef.current ||
        seq !== tasksSeqRef.current ||
        startStatusSeq !== statusSeqRef.current ||
        startAuthGen !== getAuthSessionGen() ||
        !identityConfirmedThisMountRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        getCurrentAccountScope() !== startScope
      ) {
        return
      }
      setCachedTasks(res, startEpoch)
      setTaskCounts(res.counts || null)
      setTaskItemCounts(res.item_counts || null)
    } catch {
      // Non-blocking KPI summary fetch
    }
  }

  const loadStatus = async (force = false, retryDepth = 0) => {
    if (retryDepth === 0 && statusInFlightRef.current) {
      return
    }
    statusInFlightRef.current = true
    const seq = ++statusSeqRef.current
    opsSeqRef.current += 1
    tasksSeqRef.current += 1
    setOpsLoading(false)
    invalidateClearOpsConfirm()
    identityConfirmedThisMountRef.current = false
    setIdentityConfirmedThisMount(false)
    setStatusResolvedThisMount(false)
    const startEpoch = getClientCacheEpoch()
    setLoading(true)
    setLoadError(null)
    try {
      const res = await api.status(force)
      if (!mountedRef.current || seq !== statusSeqRef.current) return
      if (startEpoch !== getClientCacheEpoch()) {
        if (retryDepth < 1) {
          void loadStatus(force, retryDepth + 1)
        }
        return
      }

      // P1-03B/C: Rate-limit preservation ONLY when incoming & cached snapshots carry the SAME verified UID scope.
      // NEVER reuse stale account/quota/storage/ops/taskCounts when account switches or identity is lost!
      const prev = getCachedStatus()
      const prevScope = resolveAccountScope(prev)
      const incomingScope = resolveAccountScope(res)
      const hasVerifiedScope = isKnownAccountScope(incomingScope)
      const lastVerified = lastVerifiedScopeRef.current
      const identityLost = !hasVerifiedScope
      const accountSwitched = Boolean(
        hasVerifiedScope && lastVerified && incomingScope !== lastVerified,
      )
      const firstVerifiedScope = Boolean(hasVerifiedScope && !lastVerified)
      if (hasVerifiedScope) {
        lastVerifiedScopeRef.current = incomingScope
        identityConfirmedThisMountRef.current = true
        setIdentityConfirmedThisMount(true)
      } else {
        identityConfirmedThisMountRef.current = false
        setIdentityConfirmedThisMount(false)
      }
      const canReusePrev = Boolean(
        prev &&
          hasVerifiedScope &&
          isKnownAccountScope(prevScope) &&
          incomingScope === prevScope,
      )

      let merged: StatusResponse = res.rate_limited ? { ...res, cached: false } : res
      if (res.rate_limited && canReusePrev && prev) {
        merged = {
          ...prev,
          ...res,
          authorized: res.account ? res.authorized : prev.authorized,
          account: res.account ?? prev.account,
          quota: res.quota ?? prev.quota,
          storage: res.storage ?? prev.storage,
          categories: res.categories?.length ? res.categories : prev.categories,
          recent_operations: Array.isArray(res.recent_operations)
            ? res.recent_operations
            : prev.recent_operations,
          rate_limited: true,
          cached: true,
        }
      }

      let nextEp = -1
      internalCacheWriteRef.current = true
      try {
        nextEp = setCachedStatus(merged, startEpoch)
      } finally {
        internalCacheWriteRef.current = false
      }
      const postStatusEpoch = nextEp >= 0 ? nextEp : startEpoch
      setData(merged)
      setStatusResolvedThisMount(true)
      if (hasVerifiedScope && Array.isArray(merged.recent_operations)) {
        setOps(merged.recent_operations)
      } else if (identityLost || accountSwitched || firstVerifiedScope) {
        // P1-03C: Never retain previous account's recent_operations when new account omits optional field
        setOps([])
      }
      if (identityLost || accountSwitched || firstVerifiedScope) {
        // P1-03C: Immediately wipe stale account's failed/queue task KPI counts
        tasksSeqRef.current += 1
        setTaskCounts(null)
        setTaskItemCounts(null)
      }
      if (hasVerifiedScope) {
        void loadTaskSummary(postStatusEpoch, incomingScope, seq)
      }
      if (res.rate_limited) {
        toast.warning(
          merged.cached
            ? '115 接口触发限流，已沿用上次缓存快照'
            : '115 接口触发限流，暂未获取到完整账号资料',
        )
      }
    } catch (err: any) {
      if (!mountedRef.current || seq !== statusSeqRef.current || startEpoch !== getClientCacheEpoch()) {
        return
      }
      identityConfirmedThisMountRef.current = false
      setIdentityConfirmedThisMount(false)
      setStatusResolvedThisMount(false)
      invalidateClearOpsConfirm()
      setConfirmReauth(false)
      setOps([])
      setTaskCounts(null)
      setTaskItemCounts(null)
      // Clear stale account UI if no valid cache exists for current epoch
      if (!getCachedStatus()) {
        setData(null)
      }
      const msg = err?.message || '获取系统状态失败'
      setLoadError(msg)
      toastPrivacyError(err, '获取系统状态失败')
    } finally {
      if (seq === statusSeqRef.current) {
        statusInFlightRef.current = false
        if (mountedRef.current) {
          setLoading(false)
        }
      }
    }
  }

  const loadOpsOnly = async (manual = false) => {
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
      const res = await api.operations(15)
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
      const items = res.items || []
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
      if (manual) toast.success('已刷新近期操作审计流')
    } catch (err: any) {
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
      if (manual) {
        toastPrivacyError(err, '刷新操作审计记录失败')
      }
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
      toast.success('已清空最近的操作记录')
    } catch (err: any) {
      if (!isClearResponseValid()) return
      toastPrivacyError(err, '清空失败')
    } finally {
      if (mountedRef.current && clearSeq === clearOpsSeqRef.current) {
        setClearingOps(false)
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
      setQrLoading(false)

      const pollOnce = async () => {
        if (gen !== pollGenRef.current) return
        try {
          const st = await api.qrStatus(res.session_id)
          if (gen !== pollGenRef.current) return
          setQrSession(st)
          if (st.status === 'authorized') {
            stopQrPolling()
            clearAccountScopedCaches()
            // P1-03: Immediately wipe previous 115 account/quota/storage UI before loading new account
            lastVerifiedScopeRef.current = ''
            identityConfirmedThisMountRef.current = false
            setIdentityConfirmedThisMount(false)
            setStatusResolvedThisMount(false)
            invalidateClearOpsConfirm()
            setConfirmReauth(false)
            setData(null)
            setOps([])
            setTaskCounts(null)
            setTaskItemCounts(null)
            toast.success('115 扫码授权成功')
            window.setTimeout(() => {
              setQrOpen(false)
              void loadStatus(true)
            }, 850)
            return
          }
          if (st.status === 'expired' || st.status === 'error' || st.status === 'cancelled') {
            stopQrPolling()
            setQrError(st.message || '二维码已过期，请重新生成')
            return
          }
          pollTimerRef.current = window.setTimeout(() => {
            void pollOnce()
          }, 2000)
        } catch (err: any) {
          if (gen !== pollGenRef.current) return
          stopQrPolling()
          setQrError(err?.message || '查询扫码状态失败，请重试')
        }
      }

      pollTimerRef.current = window.setTimeout(() => {
        void pollOnce()
      }, 2000)
    } catch (err: any) {
      if (gen !== pollGenRef.current) return
      const msg = err?.message || '生成 115 二维码失败'
      setQrError(msg)
      setQrLoading(false)
      toastPrivacyError(err, '生成 115 二维码失败')
    }
  }

  const identityVerified =
    !loading &&
    statusResolvedThisMount &&
    identityConfirmedThisMount &&
    isKnownAccountScope(resolveAccountScope(data))
  const resolvedStatus = statusResolvedThisMount && !loading ? data : null
  const verifiedData = identityVerified ? data : null
  const verifiedAccount =
    verifiedData?.authorized && verifiedData.account ? verifiedData.account : null
  const visibleStorage = verifiedData?.storage ?? null
  const visibleQuota = verifiedData?.quota ?? null
  const visibleOps = identityVerified ? ops : []
  const visibleTaskCounts = identityVerified ? taskCounts : null
  const visibleTaskItemCounts = identityVerified ? taskItemCounts : null
  const isUnauthorized = Boolean(resolvedStatus && !resolvedStatus.authorized)
  const isAuthorizedPendingProfile = Boolean(resolvedStatus?.authorized && !verifiedAccount)
  const canQrAuth = (resolvedStatus ?? data)?.can_qr_auth !== false

  const requestQrAuth = () => {
    if (loading) {
      toast.info('正在确认 115 授权状态，请稍候再试…')
      return
    }
    if (resolvedStatus && !resolvedStatus.authorized && resolvedStatus.can_qr_auth === false) {
      toast.info('尚未配置 115 开放平台 AppID，正在前往核心凭证设置…')
      onNavigate('settings', 'core')
      scrollToSettingAnchor('app-id-115')
      return
    }
    if (!statusResolvedThisMount) {
      if (data?.can_qr_auth === false) {
        toast.info('尚未配置 115 开放平台 AppID，正在前往核心凭证设置…')
        onNavigate('settings', 'core')
        scrollToSettingAnchor('app-id-115')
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
    const activeSid = qrSession?.session_id
    const activeStatus = qrSession?.status
    stopQrPolling()
    if (activeSid && (activeStatus === 'waiting' || activeStatus === 'scanned')) {
      api.qrCancel(activeSid).catch(() => {})
    }
    setQrOpen(false)
  }

  // P2-07 & P2-02: Wait for first valid live status snapshot before consuming autoOpenQr; on cold-start failure allow neutral QR recovery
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
    void loadStatus(false)
    const unsubscribe = subscribeClientCacheEpoch(({ accountScope }) => {
      if (!mountedRef.current || internalCacheWriteRef.current) return
      const curKnown = isKnownAccountScope(accountScope)
      if (!curKnown || !lastVerifiedScopeRef.current || accountScope !== lastVerifiedScopeRef.current) {
        statusSeqRef.current += 1
        statusInFlightRef.current = false
        opsSeqRef.current += 1
        tasksSeqRef.current += 1
        lastVerifiedScopeRef.current = ''
        identityConfirmedThisMountRef.current = false
        setIdentityConfirmedThisMount(false)
        setStatusResolvedThisMount(false)
        invalidateClearOpsConfirm()
        setLoading(false)
        setOpsLoading(false)
        setConfirmReauth(false)
        setData(null)
        setLoadError(null)
        setOps([])
        setTaskCounts(null)
        setTaskItemCounts(null)
      }
    })
    return () => {
      mountedRef.current = false
      statusSeqRef.current += 1
      statusInFlightRef.current = false
      opsSeqRef.current += 1
      clearOpsSeqRef.current += 1
      tasksSeqRef.current += 1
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

  const tgVisual = getTgStatusVisual(
    data?.tg_status?.state,
    data?.tg_status?.bot_username,
    privacyMode,
  )

  const qrFrameState: 'loading' | 'ready' | 'error' = qrLoading
    ? 'loading'
    : qrError || qrSession?.status === 'expired' || qrSession?.status === 'error'
    ? 'error'
    : qrSession?.qr_data_url
    ? 'ready'
    : 'loading'

  const failedCount = visibleTaskCounts?.fail ?? 0
  const runningCount = visibleTaskCounts?.run ?? 0
  const retryCount = visibleTaskCounts?.retry ?? 0
  const failedItemsCount = visibleTaskItemCounts?.failed_items ?? 0
  const dueRetryItemsCount = visibleTaskItemCounts?.due_retry_items ?? 0

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.2, ease: [0.23, 1, 0.32, 1] }}
      className="space-y-6"
    >
      {/* Page Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl sm:text-2xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
            运行总览
          </h1>
          <p className="text-xs mt-1 tabular-nums" style={{ color: 'var(--text-secondary)' }}>
            {data?.version || 'Telegram-115Bot'} · 双层缓存秒显，默认手动按需刷新以保护 115 接口额度
          </p>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={loading}
            onClick={requestQrAuth}
            className="prism-btn-secondary h-9 px-3.5 rounded-xl text-xs sm:text-sm inline-flex items-center gap-1.5 disabled:opacity-55"
          >
            {isUnauthorized && !canQrAuth ? (
              <>
                <KeyRound className="w-4 h-4" style={{ color: 'var(--warning)' }} />
                配置 115 AppID
              </>
            ) : (
              <>
                <QrCode className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                {verifiedAccount || isAuthorizedPendingProfile ? '重新扫码授权' : '115 扫码授权'}
              </>
            )}
          </button>
          <button
            type="button"
            onClick={() => onNavigate('download')}
            className="prism-btn-primary h-9 px-4 rounded-xl text-xs sm:text-sm inline-flex items-center gap-1.5"
          >
            <DownloadCloud className="w-4 h-4" />
            添加下载
          </button>
        </div>
      </div>

      {/* Refresh Control Bar (includes non-shifting 2px progress bar while refreshing) */}
      <RefreshControlBar
        storageKey="tg115_refresh_dashboard"
        defaultIntervalSec={0}
        updatedText={resolvedStatus?.updated_text || resolvedStatus?.server_time}
        cached={resolvedStatus?.cached}
        loading={loading}
        onForceRefresh={() => loadStatus(true)}
      />

      {/* Rate-Limited Preservation Banner */}
      {resolvedStatus?.rate_limited && (
        <div
          role="alert"
          className="rounded-2xl px-4 py-3.5 flex flex-wrap items-center justify-between gap-3 text-xs leading-relaxed"
          style={{
            backgroundColor: 'var(--warning-soft)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
          }}
        >
          <div className="flex items-start gap-2.5 min-w-0">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="space-y-0.5">
              <div className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                115 开放平台触发访问限流
                {formatSafeErrorCode(resolvedStatus.error_code, privacyMode)
                  ? `（错误码 ${formatSafeErrorCode(resolvedStatus.error_code, privacyMode)}）`
                  : ''}
                {resolvedStatus.cached ? ' · 已保留上次缓存数据' : ' · 暂未获取完整账号资料'}
              </div>
              <div style={{ color: 'var(--text-secondary)' }}>
                {getPrivacySafeMessage(
                  '建议保持「手动刷新」或调大自动刷新间隔，等待 1–3 分钟后再刷新恢复实时同步。',
                  resolvedStatus.error,
                  privacyMode,
                )}
              </div>
            </div>
          </div>
          <button
            type="button"
            disabled={loading}
            onClick={() => void loadStatus(true)}
            className="prism-btn-secondary h-8 px-3 rounded-lg text-xs shrink-0"
          >
            稍后重试
          </button>
        </div>
      )}

      {/* Telegram Bot Error / Stopped High-Contrast Alert Banner */}
      {data?.tg_status && (data.tg_status.state === 'error' || data.tg_status.state === 'stopped') && (
        <div
          role="alert"
          className="rounded-2xl px-4 py-3.5 flex flex-wrap items-center justify-between gap-3 text-xs leading-relaxed"
          style={{
            backgroundColor:
              data.tg_status.state === 'error' ? 'var(--danger-soft)' : 'var(--warning-soft)',
            border: `1px solid ${
              data.tg_status.state === 'error' ? 'var(--danger-border)' : 'var(--warning-border)'
            }`,
            color: data.tg_status.state === 'error' ? 'var(--danger)' : 'var(--warning)',
          }}
        >
          <div className="flex items-start gap-2.5 min-w-0">
            <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="space-y-0.5">
              <div className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                Telegram Bot 当前状态：{tgVisual.label}
              </div>
              <div style={{ color: 'var(--text-secondary)' }}>
                {getPrivacySafeMessage(
                  '机器人进程未在线，请前往核心凭证检查 Bot Token、代理网络或点击热重启。',
                  data.tg_status.last_error,
                  privacyMode,
                )}
              </div>
            </div>
          </div>
          <button
            type="button"
            onClick={() => {
              onNavigate('settings', 'core')
              scrollToSettingAnchor('tg-bot')
            }}
            className="prism-btn-secondary h-8 px-3 rounded-lg text-xs shrink-0 inline-flex items-center gap-1"
          >
            前往设置
            <ArrowRight className="w-3.5 h-3.5" />
          </button>
        </div>
      )}

      {/* Initial Loading Skeleton (never misreports "115 未授权") */}
      {!data && loading ? (
        <div className="space-y-5" aria-busy="true" aria-label="正在加载运行总览">
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-5">
            <div className="prism-card rounded-2xl lg:col-span-2 h-56 space-y-4">
              <div className="flex items-center justify-between">
                <div className="prism-skeleton h-6 w-48" />
                <div className="prism-skeleton h-5 w-24 rounded-full" />
              </div>
              <div className="prism-skeleton h-4 w-64" />
              <div className="prism-skeleton h-9 w-40 mt-4" />
              <div className="prism-skeleton h-2.5 w-full rounded-full" />
              <div className="flex gap-2 pt-3">
                <div className="prism-skeleton h-8 w-28 rounded-lg" />
                <div className="prism-skeleton h-8 w-28 rounded-lg" />
              </div>
            </div>
            <div className="prism-card rounded-2xl h-56 space-y-4">
              <div className="prism-skeleton h-4 w-28" />
              <div className="prism-skeleton h-9 w-36" />
              <div className="prism-skeleton h-2 w-full rounded-full" />
              <div className="space-y-2 pt-4">
                <div className="prism-skeleton h-4 w-full" />
                <div className="prism-skeleton h-4 w-full" />
                <div className="prism-skeleton h-4 w-full" />
              </div>
            </div>
          </div>
          <div className="grid grid-cols-1 lg:grid-cols-5 gap-5">
            <div className="prism-card rounded-2xl lg:col-span-2 h-56 space-y-3">
              <div className="prism-skeleton h-5 w-36" />
              <div className="prism-skeleton h-9 w-full rounded-xl" />
              <div className="prism-skeleton h-7 w-full" />
              <div className="prism-skeleton h-7 w-full" />
            </div>
            <div className="prism-card rounded-2xl lg:col-span-3 h-56 space-y-3">
              <div className="prism-skeleton h-5 w-40" />
              <div className="prism-skeleton h-8 w-full" />
              <div className="prism-skeleton h-8 w-full" />
              <div className="prism-skeleton h-8 w-full" />
            </div>
          </div>
        </div>
      ) : !data && loadError ? (
        /* Dedicated High-Contrast Failure Card */
        <div
          role="alert"
          className="rounded-2xl p-6 flex flex-col sm:flex-row sm:items-center justify-between gap-4"
          style={{
            backgroundColor: 'var(--danger-soft)',
            border: '1px solid var(--danger-border)',
          }}
        >
          <div className="flex items-start gap-3">
            <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
            <div className="space-y-1">
              <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                加载运行总览失败
              </h2>
              <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                {getPrivacySafeErrorMessage(loadError, '获取系统状态失败', privacyMode)}
              </p>
            </div>
          </div>
          <button
            type="button"
            disabled={loading}
            onClick={() => void loadStatus(true)}
            className="prism-btn-primary h-9 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 shrink-0"
          >
            <RefreshCw
              data-loading-spinner={loading ? 'true' : undefined}
              className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`}
            />
            <span>{loading ? '重试中…' : '立即重试'}</span>
          </button>
        </div>
      ) : (
        <>
          {/* Asymmetric Bento Telemetry Row */}
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-5">
            {/* Primary Hero Card: 115 Account + Storage Capacity */}
            <section className="prism-card prism-card-accent rounded-2xl lg:col-span-2 flex flex-col justify-between gap-5 overflow-hidden">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="space-y-1.5 min-w-0">
                  <div className="flex items-center gap-2.5">
                    <h2 className="text-base sm:text-lg font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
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
                        className="inline-flex items-center gap-1 text-xs font-medium px-2.5 py-0.5 rounded-full shrink-0"
                        style={{
                          backgroundColor: 'var(--success-soft)',
                          color: 'var(--success)',
                          border: '1px solid var(--success-border)',
                        }}
                      >
                        <CheckCircle2 className="w-3.5 h-3.5" />
                        已授权
                      </span>
                    ) : isUnauthorized ? (
                      <span
                        className="inline-flex items-center gap-1 text-xs font-medium px-2.5 py-0.5 rounded-full shrink-0"
                        style={{
                          backgroundColor: 'var(--danger-soft)',
                          color: 'var(--danger)',
                          border: '1px solid var(--danger-border)',
                        }}
                      >
                        <AlertTriangle className="w-3.5 h-3.5" />
                        需授权
                      </span>
                    ) : (
                      <span
                        className="inline-flex items-center gap-1 text-xs font-medium px-2.5 py-0.5 rounded-full shrink-0"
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
                  {verifiedAccount ? (
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs" style={{ color: 'var(--text-secondary)' }}>
                      <span className="font-mono tabular-nums">
                        UID{' '}
                        {String(verifiedAccount.user_id ?? '').trim()
                          ? privacyMode
                            ? maskUid(verifiedAccount.user_id)
                            : String(verifiedAccount.user_id).trim()
                          : '—'}
                      </span>
                      <span style={{ color: 'var(--accent)' }} className="font-medium">{verifiedAccount.vip_level}</span>
                      <span className="tabular-nums">到期 {verifiedAccount.vip_expire}</span>
                    </div>
                  ) : isAuthorizedPendingProfile ? (
                    <div className="space-y-2">
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        115 开放平台已授权，但账号资料因限流暂未返回，请稍后手动刷新获取完整信息。
                      </p>
                      <div className="flex flex-wrap items-center gap-2">
                        <button
                          type="button"
                          disabled={loading}
                          onClick={() => void loadStatus(true)}
                          className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-55"
                        >
                          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} style={{ color: 'var(--accent)' }} />
                          <span>立即刷新资料</span>
                        </button>
                        <button
                          type="button"
                          onClick={requestQrAuth}
                          className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                        >
                          <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                          <span>重新扫码授权</span>
                        </button>
                      </div>
                    </div>
                  ) : isUnauthorized && !canQrAuth ? (
                    <div className="space-y-2">
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        尚未配置 115 开放平台 AppID，请先填写 AppID 后再执行扫码授权。
                      </p>
                      <button
                        type="button"
                        onClick={() => {
                          onNavigate('settings', 'core')
                          scrollToSettingAnchor('app-id-115')
                        }}
                        className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                      >
                        <KeyRound className="w-3.5 h-3.5" style={{ color: 'var(--warning)' }} />
                        先配置 115 AppID
                      </button>
                    </div>
                  ) : isUnauthorized ? (
                    <div className="space-y-2">
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        115 Token 尚未配置或已过期，请使用手机 115 App 扫码重新绑定。
                      </p>
                      <button
                        type="button"
                        onClick={requestQrAuth}
                        className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                      >
                        <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                        立即 115 扫码授权
                      </button>
                    </div>
                  ) : (
                    <div className="space-y-2">
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        {loading
                          ? '正在向服务端确认当前 115 账号身份、容量与配额，期间已隐藏旧快照。'
                          : '尚未确认当前 115 账号状态，可刷新获取最新快照，或通过扫码授权恢复绑定。'}
                      </p>
                      <div className="flex flex-wrap items-center gap-2">
                        <button
                          type="button"
                          disabled={loading}
                          onClick={() => void loadStatus(true)}
                          className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-55"
                        >
                          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} style={{ color: 'var(--accent)' }} />
                          <span>{loading ? '确认中…' : '刷新账号状态'}</span>
                        </button>
                        <button
                          type="button"
                          disabled={loading}
                          onClick={requestQrAuth}
                          className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-55"
                        >
                          <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                          <span>115 扫码授权</span>
                        </button>
                      </div>
                    </div>
                  )}
                </div>

                <div className="flex items-center gap-1.5 text-xs" style={{ color: 'var(--text-secondary)' }}>
                  <HardDrive className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                  <span>115 网盘空间</span>
                </div>
              </div>

              {/* Storage Progress Visualization */}
              {visibleStorage ? (
                <div className="space-y-2.5">
                  <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <div className="flex items-baseline gap-2">
                      <span className="text-2xl sm:text-3xl font-semibold tracking-tight tabular-nums" style={{ color: 'var(--text-primary)' }}>
                        {visibleStorage.remain}
                      </span>
                      <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>可用空间</span>
                    </div>
                    <div className="text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                      已用 <strong style={{ color: 'var(--text-primary)' }}>{visibleStorage.used}</strong> / 总计 {visibleStorage.total}（{storagePct}%）
                    </div>
                  </div>
                  <div
                    className="w-full h-2.5 rounded-full overflow-hidden"
                    style={{ backgroundColor: 'var(--bg-subtle)' }}
                  >
                    <div
                      className="h-full rounded-full transition-[width] duration-300"
                      style={{
                        width: `${storagePct}%`,
                        backgroundColor: storagePct > 90 ? 'var(--warning)' : 'var(--accent)',
                      }}
                    />
                  </div>
                </div>
              ) : (
                <div className="text-xs py-2" style={{ color: 'var(--text-secondary)' }}>
                  {loading ? '正在确认网盘容量…' : identityVerified ? '暂无网盘容量信息' : '账号身份确认后展示网盘容量'}
                </div>
              )}

              {/* Quick Navigation & Clickable Task KPI Strip */}
              <div
                className="pt-4 flex flex-wrap items-center gap-2"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <button
                  type="button"
                  onClick={() => onNavigate('tasks')}
                  className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 tabular-nums"
                >
                  <ListTodo className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                  任务队列
                  {runningCount > 0 && (
                    <span
                      className="px-1.5 py-0.2 rounded-full text-xs font-semibold"
                      style={{ backgroundColor: 'var(--info-soft)', color: 'var(--info)' }}
                    >
                      {runningCount.toLocaleString()} 进行
                    </span>
                  )}
                </button>
                {(retryCount > 0 || failedItemsCount > 0) && (
                  <button
                    type="button"
                    onClick={() => onNavigate('tasks', undefined, false, 'retry')}
                    title={
                      dueRetryItemsCount > 0
                        ? `共 ${failedItemsCount.toLocaleString()} 条未完成链接，其中 ${dueRetryItemsCount.toLocaleString()} 条已到期可重试`
                        : '查看全部待重试任务组'
                    }
                    className="h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 tabular-nums cursor-pointer transition-transform active:scale-[0.97]"
                    style={{
                      backgroundColor: 'var(--warning-soft)',
                      color: 'var(--warning)',
                      border: '1px solid var(--warning-border)',
                    }}
                  >
                    <span>
                      待重试 {retryCount.toLocaleString()} 组
                      {failedItemsCount > 0 ? ` · ${failedItemsCount.toLocaleString()} 条链接` : ''}
                    </span>
                    <ArrowRight className="w-3 h-3 shrink-0" />
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => onNavigate('tasks', undefined, false, 'fail')}
                  className="h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 tabular-nums cursor-pointer transition-transform active:scale-[0.97]"
                  style={
                    failedCount > 0
                      ? {
                          backgroundColor: 'var(--danger-soft)',
                          color: 'var(--danger)',
                          border: '1px solid var(--danger-border)',
                        }
                      : {
                          backgroundColor: 'var(--bg-subtle)',
                          color: 'var(--text-secondary)',
                          border: '1px solid var(--border-control)',
                        }
                  }
                >
                  {identityVerified && failedCount > 0 && <AlertCircle className="w-3.5 h-3.5" />}
                  <span>失败任务 {identityVerified && visibleTaskCounts ? failedCount.toLocaleString() : '—'}</span>
                  <ArrowRight className="w-3 h-3" />
                </button>
                <button
                  type="button"
                  onClick={() => onNavigate('cloud')}
                  className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                >
                  <Cloud className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                  115 云端任务
                </button>
                {(docsEnabled === true || data?.docs_enabled === true) && (
                  <a
                    href="/docs"
                    target="_blank"
                    rel="noreferrer"
                    className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 ml-auto"
                  >
                    Swagger API
                    <ExternalLink className="w-3 h-3" style={{ color: 'var(--text-muted)' }} />
                  </a>
                )}
              </div>
            </section>

            {/* Side Telemetry Card: Offline Quota & Runtime Pulse */}
            <section className="prism-card prism-card-accent rounded-2xl flex flex-col justify-between gap-4">
              <div className="space-y-3">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                    离线下载配额
                  </span>
                  <Ticket className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                </div>

                {visibleQuota ? (
                  <>
                    <div className="flex items-baseline gap-2">
                      <span className="text-3xl font-semibold tracking-tight tabular-nums" style={{ color: 'var(--accent)' }}>
                        {visibleQuota.surplus}
                      </span>
                      <span className="text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                        / {visibleQuota.total}（已用 {visibleQuota.used}）
                      </span>
                    </div>
                    <div
                      className="w-full h-2 rounded-full overflow-hidden"
                      style={{ backgroundColor: 'var(--bg-subtle)' }}
                    >
                      <div
                        className="h-full rounded-full transition-[width] duration-300"
                        style={{
                          width: `${quotaPct}%`,
                          backgroundColor: quotaPct < 15 ? 'var(--danger)' : 'var(--success)',
                        }}
                      />
                    </div>
                    {visibleQuota.reset_packages && visibleQuota.reset_packages.length > 0 && (
                      <div className="space-y-1 pt-0.5">
                        {visibleQuota.reset_packages.slice(0, 2).map((pkg, idx) => (
                          <div key={idx} className="text-xs truncate tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                            {pkg.name}：{pkg.expire_text}（{pkg.countdown}）
                          </div>
                        ))}
                      </div>
                    )}
                  </>
                ) : (
                  <div className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                    {loading ? '正在确认配额信息…' : identityVerified ? '暂无配额信息' : '账号身份确认后展示配额'}
                  </div>
                )}
              </div>

              {/* Runtime Pulse Indicators (including Telegram Bot status) */}
              <div
                className="pt-3.5 space-y-2.5 text-xs"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="inline-flex items-center gap-2" style={{ color: 'var(--text-secondary)' }}>
                    <Send className="w-3.5 h-3.5 shrink-0" style={{ color: tgVisual.dot }} />
                    Telegram Bot
                  </span>
                  <button
                    type="button"
                    onClick={() => {
                      onNavigate('settings', 'core')
                      scrollToSettingAnchor('tg-bot')
                    }}
                    className="font-medium hover:underline cursor-pointer inline-flex items-center gap-1.5 truncate"
                    style={{ color: tgVisual.fg }}
                  >
                    <span
                      className="w-2 h-2 rounded-full shrink-0"
                      style={{ backgroundColor: tgVisual.dot }}
                    />
                    <span className="truncate">{tgVisual.label}</span>
                  </button>
                </div>

                <div className="flex items-center justify-between gap-2">
                  <span className="inline-flex items-center gap-2" style={{ color: 'var(--text-secondary)' }}>
                    <span
                      className="w-2 h-2 rounded-full shrink-0"
                      style={{
                        backgroundColor: data?.auto_retry_enabled ? 'var(--success)' : 'var(--text-muted)',
                      }}
                    />
                    自动重试机制
                  </span>
                  <button
                    type="button"
                    onClick={() => {
                      onNavigate('settings', 'general')
                      scrollToSettingAnchor('auto-retry')
                    }}
                    title={
                      data?.retry_budget
                        ? `每轮上限 ${data.retry_budget.per_round} 条 · 每日上限 ${data.retry_budget.daily_limit} 条 · ${data.retry_budget.backlog_strategy_label}`
                        : undefined
                    }
                    className="font-medium tabular-nums hover:underline cursor-pointer truncate"
                    style={{ color: 'var(--text-primary)' }}
                  >
                    {data?.auto_retry_enabled
                      ? data.retry_budget
                        ? `开启 · 今日 ${data.retry_budget.daily_used}/${data.retry_budget.daily_limit} 条`
                        : `开启 · ${data.retry_max_wait_label}`
                      : '关闭'}
                  </button>
                </div>

                <div className="flex items-center justify-between gap-2">
                  <span className="inline-flex items-center gap-2" style={{ color: 'var(--text-secondary)' }}>
                    <span
                      className="w-2 h-2 rounded-full shrink-0"
                      style={{
                        backgroundColor: data?.notify_tg_on_web_download ? 'var(--accent)' : 'var(--text-muted)',
                      }}
                    />
                    TG 同步通知
                  </span>
                  <button
                    type="button"
                    onClick={() => {
                      onNavigate('settings', 'general')
                      scrollToSettingAnchor('notify-tg')
                    }}
                    className="font-medium hover:underline cursor-pointer"
                    style={{ color: data?.notify_tg_on_web_download ? 'var(--accent)' : 'var(--text-secondary)' }}
                  >
                    {data?.notify_tg_on_web_download ? '已开启' : '已关闭'}
                  </button>
                </div>
              </div>
            </section>
          </div>

          {/* Lower 2-Column Operations & Directories */}
          <div className="grid grid-cols-1 lg:grid-cols-5 gap-5">
            {/* Directories */}
            <section className="prism-card rounded-2xl lg:col-span-2 space-y-3.5">
              <div className="flex items-center justify-between gap-2">
                <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                  <FolderOpen className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                  已配置下载目录
                </h2>
                <button
                  type="button"
                  onClick={() => {
                    onNavigate('settings', 'core')
                    scrollToSettingAnchor('category-folder')
                  }}
                  className="text-xs font-medium inline-flex items-center gap-1 hover:underline cursor-pointer"
                  style={{ color: 'var(--accent)' }}
                >
                  编辑目录 <ArrowRight className="w-3 h-3" />
                </button>
              </div>

              <div
                className="rounded-xl px-3 py-2.5 flex items-center justify-between gap-2 text-xs"
                style={{
                  backgroundColor: 'var(--accent-soft)',
                  border: '1px solid var(--accent-border)',
                }}
              >
                <span className="shrink-0" style={{ color: 'var(--text-secondary)' }}>默认目录</span>
                <code className="font-mono font-medium truncate" style={{ color: 'var(--accent)' }}>
                  {!identityVerified
                    ? '待确认'
                    : verifiedData?.default_save_path
                    ? privacyMode
                      ? maskPath(verifiedData.default_save_path)
                      : verifiedData.default_save_path
                    : '未设置'}
                </code>
              </div>

              <div className="max-h-60 overflow-y-auto divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
                {flatCategories.length === 0 ? (
                  <div className="py-6 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
                    {identityVerified ? '尚未配置分类目录' : '账号身份确认后展示已配置分类目录'}
                  </div>
                ) : (
                  flatCategories.map((item) => (
                    <div
                      key={item.key}
                      className="py-2.5 flex items-center justify-between gap-3 text-xs"
                      style={{ borderColor: 'var(--border-subtle)' }}
                    >
                      <span className="font-medium shrink-0" style={{ color: 'var(--text-primary)' }}>
                        {item.label}
                      </span>
                      <code className="font-mono truncate" style={{ color: 'var(--text-secondary)' }}>
                        {privacyMode ? maskPath(item.path) : item.path}
                      </code>
                    </div>
                  ))
                )}
              </div>
            </section>

            {/* Recent Audit Stream */}
            <section className="prism-card rounded-2xl lg:col-span-3 space-y-3.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-semibold flex items-center gap-2" style={{ color: 'var(--text-primary)' }}>
                  <History className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                  近期操作审计流
                  <span className="text-xs font-normal" style={{ color: 'var(--text-secondary)' }}>
                    Web / API / TG
                  </span>
                </h2>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => void loadOpsOnly(true)}
                    disabled={opsLoading || !identityVerified}
                    className="prism-btn-secondary h-8 min-w-[78px] px-2.5 rounded-lg text-xs inline-flex items-center justify-center gap-1 disabled:opacity-50"
                  >
                    <RefreshCw
                      data-loading-spinner={opsLoading ? 'true' : undefined}
                      className={`w-3 h-3 ${opsLoading ? 'animate-spin' : ''}`}
                    />
                    <span>{opsLoading ? '刷新中' : '刷新'}</span>
                  </button>
                  {visibleOps.length > 0 && (
                    <button
                      type="button"
                      onClick={openClearOpsConfirm}
                      className="h-8 px-2.5 rounded-lg text-xs font-medium inline-flex items-center gap-1 cursor-pointer transition-transform active:scale-[0.97]"
                      style={{
                        backgroundColor: 'var(--danger-soft)',
                        color: 'var(--danger)',
                        border: '1px solid var(--danger-border)',
                      }}
                    >
                      <Trash2 className="w-3 h-3" />
                      清空
                    </button>
                  )}
                </div>
              </div>

              {visibleOps.length === 0 ? (
                <div className="py-10 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
                  {identityVerified
                    ? '暂无操作记录，提交下载、修改配置或清理云端任务后会在此实时沉淀'
                    : loading
                    ? '正在确认当前 115 账号身份，确认后将展示本账号近期操作审计流'
                    : '尚未确认当前 115 账号身份，刷新确认后将展示本账号近期操作审计流'}
                </div>
              ) : (
                <div className="max-h-72 overflow-y-auto divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
                  {visibleOps.map((op) => (
                    <div
                      key={op.id}
                      className="py-2.5 flex flex-col sm:flex-row sm:items-center justify-between gap-1.5 text-xs"
                      style={{ borderColor: 'var(--border-subtle)' }}
                    >
                      <div className="flex flex-wrap items-center gap-2 min-w-0">
                        <span
                          className="px-2 py-0.5 rounded-md text-xs font-medium shrink-0"
                          style={{
                            backgroundColor: 'var(--bg-subtle)',
                            color: 'var(--text-secondary)',
                            border: '1px solid var(--border-control)',
                          }}
                        >
                          {op.source}
                        </span>
                        <span className="font-medium shrink-0" style={{ color: 'var(--text-primary)' }}>
                          {op.action}
                        </span>
                        <span className="break-all" style={{ color: 'var(--text-secondary)' }}>
                          {privacyMode ? maskText(op.summary) : op.summary}
                        </span>
                      </div>
                      <span className="text-xs font-mono tabular-nums shrink-0" style={{ color: 'var(--text-muted)' }}>
                        {op.created_text}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </section>
          </div>
        </>
      )}

      {/* 115 QR Authorization Modal (3-state Fixed-Dimension QrSafeFrame, Portaled to body) */}
      {qrOpen &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={qrDialogRef}
            tabIndex={-1}
            className="fixed inset-0 z-[75] flex items-center justify-center p-4 outline-none"
            style={{
              backgroundColor: 'rgba(6, 8, 12, 0.68)',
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
              className="w-full max-w-[380px] rounded-2xl p-6 relative space-y-4"
              style={{
                backgroundColor: 'var(--bg-elevated)',
                border: '1px solid var(--border-control)',
                boxShadow: '0 24px 64px -16px rgba(0,0,0,0.6)',
              }}
            >
              <button
                type="button"
                data-touch-target="true"
                onClick={closeQr}
                aria-label="关闭扫码窗口"
                className="absolute right-3 top-3 w-9 h-9 rounded-xl inline-flex items-center justify-center cursor-pointer transition-transform active:scale-[0.95]"
                style={{ color: 'var(--text-secondary)' }}
              >
                <X className="w-4 h-4" />
              </button>
              <div className="space-y-1 pr-8">
                <h3 className="text-base font-semibold" style={{ color: 'var(--text-primary)' }}>
                  115 开放平台扫码授权
                </h3>
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  打开手机 115 App 扫一扫确认登录；未扫码直接关闭不会影响原登录会话
                </p>
              </div>

              <div className="flex flex-col items-center justify-center py-2 gap-3.5">
                <QrSafeFrame
                  state={qrFrameState}
                  src={qrSession?.qr_data_url}
                  size={208}
                  loadingLabel="正在向 115 请求扫码会话…"
                  errorMessage={getPrivacySafeMessage(
                    '二维码已失效，请重新生成',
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

                {qrFrameState === 'error' && (
                  <button
                    type="button"
                    disabled={qrLoading}
                    onClick={() => void beginQrFlow()}
                    className="prism-btn-primary h-9 min-w-[136px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                  >
                    <RefreshCw
                      data-loading-spinner={qrLoading ? 'true' : undefined}
                      className={`w-3.5 h-3.5 ${qrLoading ? 'animate-spin' : ''}`}
                    />
                    <span>{qrLoading ? '生成中…' : '重新生成二维码'}</span>
                  </button>
                )}
              </div>
            </div>
          </div>,
          document.body,
        )}

      <DangerConfirmModal
        open={Boolean(confirmClearOpsCtx) && identityVerified}
        title="清空近期操作审计记录"
        description="将清空本地 SQLite 中保存的 Web / API / TG 操作历史日志，不影响已下载文件或任务队列。"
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
            ? '当前 115 账号已处于有效授权状态。生成新二维码仅用于切换账号或刷新 Token，不扫码直接关闭弹窗不会影响原账号。'
            : '当前 115 账号身份尚未确认。生成新二维码可用于恢复授权或切换账号，不扫码直接关闭弹窗不会影响现有会话。'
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
