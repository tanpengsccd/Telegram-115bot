import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  CheckCircle2,
  ClipboardPaste,
  Clock,
  Info,
  KeyRound,
  Loader2,
  Lock,
  QrCode,
  RefreshCw,
  ShieldAlert,
  Trash2,
  XCircle,
} from 'lucide-react'
import { toast } from 'sonner'
import {
  api,
  bumpConfigWriteVersion,
  getCachedFullConfig,
  getClientCacheEpoch,
  getConfigWriteVersion,
  setCachedFullConfig,
  type CloudExtractConfigPayload,
  type CloudExtractQrApp,
  type CloudExtractQrAppOption,
  type CloudExtractQrSession,
  type ManageCloudExtractCookieResponse,
} from '@shared/api/client'
import { CollapsiblePanel } from '@shared/components/CollapsiblePanel'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { LockedControlGuard } from '@shared/components/LockedControlGuard'
import { QrSafeFrame } from '@shared/components/QrSafeFrame'
import { SegmentedControl } from '@shared/components/SegmentedControl'
import {
  getPrivacySafeErrorMessage,
  getPrivacySafeMessage,
  maskAccount,
  maskUid,
  toastPrivacyError,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { EmeraldSwitch } from './EmeraldSwitch'

type AcquireMode = 'paste' | 'qr'

const FALLBACK_QR_APP_OPTIONS: ReadonlyArray<CloudExtractQrAppOption> = [
  {
    app: 'alipaymini',
    ssoent: 'R2',
    label: '支付宝小程序（推荐）',
    recommended: true,
    risk_level: 'low',
    risk_hint: '独立小程序槽位，避免顶掉浏览器网页端并显著降低「IP登录异常」触发率，不影响手机 App 与官方 OpenAPI。',
  },
  {
    app: 'wechatmini',
    ssoent: 'R1',
    label: '微信小程序',
    recommended: false,
    risk_level: 'low',
    risk_hint: '独立微信小程序槽位，不顶网页端与手机 App，风控风险低。',
  },
  {
    app: 'tv',
    ssoent: 'I1',
    label: '115 安卓电视端 (TV)',
    recommended: false,
    risk_level: 'low',
    risk_hint: '独立电视端槽位，不与网页端互顶，适合长期后台使用。',
  },
  {
    app: 'qandroid',
    ssoent: 'M1',
    label: '115 管理安卓端',
    recommended: false,
    risk_level: 'medium',
    risk_hint: '独立管理端槽位；若正在使用 115 管理安卓版可能会互顶。',
  },
  {
    app: 'web',
    ssoent: 'A1',
    label: '115 网页端（高风险）',
    recommended: false,
    risk_level: 'high',
    risk_hint: '极易顶掉浏览器网页端登录，且服务器/代理 IP 易触发 115「IP登录异常」（通常需次日零点解禁）。',
  },
]

const QR_SLOT_SEGMENTS: Array<{ value: CloudExtractQrApp; label: string }> = [
  { value: 'alipaymini', label: 'alipaymini（推荐）' },
  { value: 'wechatmini', label: 'wechatmini' },
  { value: 'tv', label: 'tv' },
  { value: 'qandroid', label: 'qandroid' },
  { value: 'web', label: 'web' },
]

const INTERVAL_PRESETS = [3, 5, 10] as const

interface VerifyBannerState {
  ok: boolean
  message: string
  maskedUid?: string
  vipLevel?: string
  userName?: string
  latencyMs?: number
}

interface CloudExtractCookieCardProps {
  onConfigUpdated?: (updated: CloudExtractConfigPayload) => void
}

function syncCloudExtractToFullConfigCache(
  updated: CloudExtractConfigPayload,
  expectedEpoch: number,
) {
  const cached = getCachedFullConfig()
  if (!cached) return
  setCachedFullConfig(
    {
      ...cached,
      cloud_extract: {
        enabled: updated.enabled,
        qr_app: updated.qr_app,
        min_interval_seconds: updated.min_interval_seconds,
      },
    },
    expectedEpoch,
  )
}

export function CloudExtractCookieCard({ onConfigUpdated }: CloudExtractCookieCardProps = {}) {
  const { privacyMode, setPrivacyMode } = usePrivacyMode()

  const [config, setConfig] = useState<CloudExtractConfigPayload | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  const [acquireMode, setAcquireMode] = useState<AcquireMode>('paste')
  const [cookieInput, setCookieInput] = useState('')
  const [intervalInput, setIntervalInput] = useState('3')
  const [qrApp, setQrApp] = useState<CloudExtractQrApp>('alipaymini')

  // Single-flight locks
  const [togglingEnabled, setTogglingEnabled] = useState(false)
  const [savingInterval, setSavingInterval] = useState(false)
  const [savingCookie, setSavingCookie] = useState(false)
  const [testingCookie, setTestingCookie] = useState(false)
  const [clearingCookie, setClearingCookie] = useState(false)
  const [confirmClearOpen, setConfirmClearOpen] = useState(false)

  // Inline verification feedback
  const [verifyFeedback, setVerifyFeedback] = useState<VerifyBannerState | null>(null)

  // 3A QR scan state (recursive setTimeout + monotonic generation guard)
  const [qrSession, setQrSession] = useState<CloudExtractQrSession | null>(null)
  const [qrStarting, setQrStarting] = useState(false)
  const [qrCancelling, setQrCancelling] = useState(false)
  const [qrError, setQrError] = useState<string | null>(null)

  const loadSeqRef = useRef(0)
  const qrPollGenRef = useRef(0)
  const qrPollTimerRef = useRef<number | null>(null)
  const qrSessionRef = useRef<CloudExtractQrSession | null>(null)
  qrSessionRef.current = qrSession

  const stopQrPolling = useCallback(() => {
    qrPollGenRef.current += 1
    if (qrPollTimerRef.current !== null) {
      window.clearTimeout(qrPollTimerRef.current)
      qrPollTimerRef.current = null
    }
    setQrStarting(false)
  }, [])

  const configRef = useRef<CloudExtractConfigPayload | null>(config)
  configRef.current = config

  const applyConfigUpdate = useCallback(
    (updated: CloudExtractConfigPayload, isWrite: boolean, expectedEpoch: number) => {
      if (isWrite) {
        bumpConfigWriteVersion()
      }
      setConfig(updated)
      syncCloudExtractToFullConfigCache(updated, expectedEpoch)
      onConfigUpdated?.(updated)
    },
    [onConfigUpdated],
  )

  useEffect(() => {
    return () => {
      stopQrPolling()
      const active = qrSessionRef.current
      if (active?.session_id && (active.status === 'waiting' || active.status === 'scanned')) {
        void api.cancelCloudExtractQr(active.session_id).catch(() => {})
      }
    }
  }, [stopQrPolling])

  const loadConfig = useCallback(
    async (silent = false, retryCount = 0) => {
      const seq = ++loadSeqRef.current
      const startEpoch = getClientCacheEpoch()
      const startWriteVer = getConfigWriteVersion()
      if (!silent) setLoading(true)
      setLoadError(null)
      try {
        const res = await api.getCloudExtractConfig()
        if (seq !== loadSeqRef.current || startEpoch !== getClientCacheEpoch()) {
          return
        }
        if (startWriteVer !== getConfigWriteVersion()) {
          // P1-01B: Coalesce a bounded fresh load if no snapshot exists yet so card never strands blank
          if (!configRef.current) {
            if (retryCount < 2) {
              void loadConfig(silent, retryCount + 1)
              return
            }
            setLoadError('配置在加载期间发生了并发更新，请点击重试加载最新状态')
          }
          return
        }
        applyConfigUpdate(res, false, startEpoch)
        setIntervalInput(String(res.min_interval_seconds ?? 3))
        setQrApp(res.qr_app || 'alipaymini')
      } catch (err: any) {
        if (seq !== loadSeqRef.current || startEpoch !== getClientCacheEpoch()) return
        const msg = err?.message || '读取 115 云端在线解压配置失败'
        setLoadError(msg)
      } finally {
        if (seq === loadSeqRef.current) {
          setLoading(false)
        }
      }
    },
    [applyConfigUpdate],
  )

  useEffect(() => {
    void loadConfig(false)
  }, [loadConfig])

  // Clear any unsaved pasted plaintext if global privacy mode turns ON
  useEffect(() => {
    if (privacyMode && cookieInput) {
      setCookieInput('')
    }
  }, [privacyMode, cookieInput])

  const isBusy =
    togglingEnabled ||
    savingInterval ||
    savingCookie ||
    testingCookie ||
    clearingCookie ||
    qrStarting ||
    qrCancelling

  const qrAppOptions = useMemo(() => {
    if (config?.qr_app_options && config.qr_app_options.length > 0) {
      return config.qr_app_options
    }
    return FALLBACK_QR_APP_OPTIONS
  }, [config])

  const selectedQrMeta = useMemo(() => {
    return qrAppOptions.find((item) => item.app === qrApp) || FALLBACK_QR_APP_OPTIONS[0]
  }, [qrAppOptions, qrApp])

  const qrIsActive =
    qrSession?.status === 'waiting' || qrSession?.status === 'scanned'

  const startQrPolling = useCallback(
    (sessionId: string, gen: number) => {
      const pollOnce = async () => {
        if (gen !== qrPollGenRef.current) return
        try {
          const res = await api.getCloudExtractQrStatus(sessionId)
          if (gen !== qrPollGenRef.current) return
          setQrSession(res)

          if (res.status === 'authorized') {
            bumpConfigWriteVersion()
            setQrError(null)
            setVerifyFeedback({
              ok: true,
              message: res.message || '扫码成功，Cookie 已安全写入 0600 独立凭据',
              maskedUid: res.masked_uid,
              vipLevel: res.vip_level,
              userName: res.user_name,
            })
            toast.success('115 扫码成功，Cookie 已安全保存至 0600 独立凭据')
            void loadConfig(true)
            return
          }

          if (
            res.status === 'expired' ||
            res.status === 'error' ||
            res.status === 'cancelled'
          ) {
            if (res.status === 'error' || res.status === 'expired') {
              setQrError(res.message || '二维码已失效或扫码失败，请重新生成')
            }
            return
          }

          qrPollTimerRef.current = window.setTimeout(() => {
            void pollOnce()
          }, 1500)
        } catch (err: any) {
          if (gen !== qrPollGenRef.current) return
          const msg = err?.message || '轮询 115 Cookie 扫码状态失败'
          setQrError(msg)
        }
      }

      qrPollTimerRef.current = window.setTimeout(() => {
        void pollOnce()
      }, 1500)
    },
    [loadConfig],
  )

  const handleToggleEnabled = async (next: boolean) => {
    if (togglingEnabled || !config) return
    const startEpoch = getClientCacheEpoch()
    setTogglingEnabled(true)
    try {
      if (!next) {
        const active = qrSessionRef.current
        stopQrPolling()
        if (active?.session_id && (active.status === 'waiting' || active.status === 'scanned')) {
          void api.cancelCloudExtractQr(active.session_id).catch(() => {})
        }
        setQrSession(null)
        setQrError(null)
      }
      const updated = await api.updateCloudExtractConfig({ enabled: next })
      applyConfigUpdate(updated, true, startEpoch)
      toast.success(next ? '已启用 115 云端在线解压通道' : '已关闭 115 云端在线解压通道')
    } catch (err: any) {
      toastPrivacyError(err, '更新云端在线解压开关失败')
    } finally {
      setTogglingEnabled(false)
    }
  }

  const handleSaveInterval = async (targetVal?: number) => {
    if (!config || savingInterval) return
    const rawNum = targetVal !== undefined ? targetVal : Number(intervalInput)
    if (!Number.isFinite(rawNum)) {
      setIntervalInput(String(config.min_interval_seconds ?? 3))
      return
    }
    const clamped = Math.max(1, Math.min(60, Math.round(rawNum)))
    setIntervalInput(String(clamped))
    if (clamped === config.min_interval_seconds) return

    const startEpoch = getClientCacheEpoch()
    setSavingInterval(true)
    try {
      const updated = await api.updateCloudExtractConfig({ min_interval_seconds: clamped })
      applyConfigUpdate(updated, true, startEpoch)
      setIntervalInput(String(updated.min_interval_seconds))
      toast.success(`最小请求冷却间隔已更新为 ${updated.min_interval_seconds} 秒`)
    } catch (err: any) {
      setIntervalInput(String(config.min_interval_seconds ?? 3))
      toastPrivacyError(err, '更新最小请求冷却间隔失败')
    } finally {
      setSavingInterval(false)
    }
  }

  const applyCookieResponse = (res: ManageCloudExtractCookieResponse) => {
    setConfig((prev) => (prev ? { ...prev, cookie: res.cookie } : prev))
    setVerifyFeedback({
      ok: Boolean(res.ok && res.valid !== false),
      message: res.message,
      maskedUid: res.masked_uid || res.cookie?.masked_uid,
      vipLevel: res.vip_level || res.cookie?.vip_level,
      userName: res.user_name || res.cookie?.user_name,
      latencyMs: res.latency_ms,
    })
  }

  const handleSaveCookie = async () => {
    if (savingCookie || testingCookie || clearingCookie || privacyMode) return
    const trimmed = cookieInput.trim()
    if (!trimmed) {
      toast.error('请先粘贴包含 UID / CID / SEID 的 115 Cookie')
      return
    }
    setSavingCookie(true)
    setVerifyFeedback(null)
    try {
      const res = await api.manageCloudExtractCookie({
        action: 'save',
        cookie: trimmed,
        verify: true,
      })
      bumpConfigWriteVersion()
      applyCookieResponse(res)
      // One-time paste input: immediately clear plaintext after atomic save
      setCookieInput('')
      toast.success('115 Cookie 校验通过并已原子写入 0600 独立凭据')
    } catch (err: any) {
      const msg = err?.message || '校验并保存 Cookie 失败'
      setVerifyFeedback({ ok: false, message: msg })
      toastPrivacyError(err, '校验并保存 Cookie 失败')
    } finally {
      setSavingCookie(false)
    }
  }

  const handleTestCookie = async () => {
    if (testingCookie || savingCookie || clearingCookie) return
    // In QR mode, NEVER read or send stale pasted cookie text — only test the saved credential
    const trimmed = acquireMode === 'paste' && !privacyMode ? cookieInput.trim() : ''
    if (!trimmed && !config?.cookie.configured) {
      toast.error(
        acquireMode === 'qr'
          ? '尚未保存 Cookie，请先完成扫码后再测试'
          : '尚未保存 Cookie，请先粘贴 Cookie 或通过扫码获取',
      )
      return
    }
    setTestingCookie(true)
    setVerifyFeedback(null)
    try {
      const res = await api.manageCloudExtractCookie({
        action: 'test',
        dry_run: true,
        cookie: trimmed || undefined,
      })
      applyCookieResponse(res)
      if (res.ok && res.valid) {
        toast.success(
          `Cookie 有效${res.latency_ms ? `（耗时 ${res.latency_ms}ms）` : ''}`,
        )
      } else {
        toastPrivacyError(
          res.message ? new Error(res.message) : null,
          'Cookie 校验未通过或已过期',
        )
      }
    } catch (err: any) {
      const msg = err?.message || '测试 Cookie 有效性失败'
      setVerifyFeedback({ ok: false, message: msg })
      toastPrivacyError(err, '测试 Cookie 有效性失败')
    } finally {
      setTestingCookie(false)
    }
  }

  const handleConfirmClearCookie = async () => {
    if (clearingCookie) return
    setClearingCookie(true)
    try {
      stopQrPolling()
      const res = await api.manageCloudExtractCookie({ action: 'clear' })
      bumpConfigWriteVersion()
      setConfig((prev) => (prev ? { ...prev, cookie: res.cookie } : prev))
      setCookieInput('')
      setVerifyFeedback(null)
      setQrSession(null)
      setQrError(null)
      setConfirmClearOpen(false)
      toast.success('已清除本地 115 Cookie 凭据文件')
    } catch (err: any) {
      toastPrivacyError(err, '清除 Cookie 失败')
    } finally {
      setClearingCookie(false)
    }
  }

  const handleSelectQrApp = async (next: CloudExtractQrApp) => {
    if (next === qrApp) return
    setQrApp(next)
    setQrError(null)
    const active = qrSessionRef.current
    if (qrStarting || (active && (active.status === 'waiting' || active.status === 'scanned'))) {
      stopQrPolling()
      setQrStarting(false)
      if (active?.session_id) {
        void api.cancelCloudExtractQr(active.session_id).catch(() => {})
      }
      setQrSession(null)
    }
    if (config && config.qr_app !== next) {
      const startEpoch = getClientCacheEpoch()
      try {
        const updated = await api.updateCloudExtractConfig({ qr_app: next })
        applyConfigUpdate(updated, true, startEpoch)
      } catch (err: any) {
        toastPrivacyError(err, '保存默认扫码槽位失败')
      }
    }
  }

  const handleStartQr = async () => {
    if (qrStarting || privacyMode || !config?.enabled) return
    stopQrPolling()
    const gen = qrPollGenRef.current
    setQrStarting(true)
    setQrError(null)
    setQrSession(null)
    try {
      const sess = await api.startCloudExtractQr(qrApp)
      if (gen !== qrPollGenRef.current) {
        if (sess?.session_id) {
          void api.cancelCloudExtractQr(sess.session_id).catch(() => {})
        }
        return
      }
      setQrSession(sess)
      startQrPolling(sess.session_id, gen)
    } catch (err: any) {
      if (gen !== qrPollGenRef.current) return
      const msg = err?.message || '生成 115 扫码二维码失败'
      setQrError(msg)
      toastPrivacyError(err, '生成 115 扫码二维码失败')
    } finally {
      if (gen === qrPollGenRef.current) {
        setQrStarting(false)
      }
    }
  }

  const handleCancelQr = async () => {
    const active = qrSessionRef.current
    if (!active?.session_id || qrCancelling) return
    setQrCancelling(true)
    stopQrPolling()
    setQrStarting(false)
    // Immediately clear stale QR image so cancelled/expired codes cannot still be scanned
    setQrSession(null)
    setQrError(null)
    try {
      const res = await api.cancelCloudExtractQr(active.session_id)
      if (res?.cancelled) {
        toast.info('已取消 115 Cookie 扫码会话，原有凭据不受影响')
      } else {
        toast.warning('服务端未确认取消该扫码会话（可能已过期或已完成），已清理本地二维码')
        void loadConfig(true)
      }
    } catch (err: any) {
      toast.warning(
        `${getPrivacySafeErrorMessage(err, '取消扫码请求未送达服务端')}，已停止本地轮询并清理二维码`,
      )
    } finally {
      setQrCancelling(false)
    }
  }

  const statusPill = useMemo(() => {
    if (!config) return null
    if (!config.enabled) {
      return {
        label: '默认关闭',
        bg: 'var(--bg-subtle)',
        fg: 'var(--text-secondary)',
        border: 'var(--border-subtle)',
        dot: 'var(--text-muted)',
      }
    }
    if (!config.cookie.configured) {
      return {
        label: '已启用 · 未配置',
        bg: 'var(--warning-soft)',
        fg: 'var(--warning)',
        border: 'var(--warning-border)',
        dot: 'var(--warning)',
      }
    }
    if (config.cookie.last_verified_ok === false) {
      return {
        label: '已启用 · 校验异常',
        bg: 'var(--danger-soft)',
        fg: 'var(--danger)',
        border: 'var(--danger-border)',
        dot: 'var(--danger)',
      }
    }
    if (config.cookie.last_verified_ok === true) {
      return {
        label: '已启用 · 已校验',
        bg: 'var(--success-soft)',
        fg: 'var(--success)',
        border: 'var(--success-border)',
        dot: 'var(--success)',
      }
    }
    return {
      label: '已启用 · 已配置',
      bg: 'var(--info-soft)',
      fg: 'var(--info)',
      border: 'var(--info-border)',
      dot: 'var(--info)',
    }
  }, [config])

  const displaySavedUid = config?.cookie.masked_uid
    ? privacyMode
      ? maskUid(config.cookie.masked_uid)
      : config.cookie.masked_uid
    : ''

  const displayUserName = config?.cookie.user_name
    ? privacyMode
      ? maskAccount(config.cookie.user_name)
      : config.cookie.user_name
    : ''

  const qrFrameState: 'loading' | 'ready' | 'error' = qrStarting
    ? 'loading'
    : qrError || qrSession?.status === 'error' || qrSession?.status === 'expired'
    ? 'error'
    : qrSession?.qr_data_url
    ? 'ready'
    : 'loading'

  const calloutStyle =
    selectedQrMeta.risk_level === 'high'
      ? {
          bg: 'var(--danger-soft)',
          border: 'var(--danger-border)',
          fg: 'var(--danger)',
          Icon: AlertTriangle,
        }
      : selectedQrMeta.risk_level === 'medium'
      ? {
          bg: 'var(--warning-soft)',
          border: 'var(--warning-border)',
          fg: 'var(--warning)',
          Icon: AlertTriangle,
        }
      : {
          bg: 'var(--info-soft)',
          border: 'var(--info-border)',
          fg: 'var(--info)',
          Icon: Info,
        }
  const CalloutIcon = calloutStyle.Icon

  const footerStatusBadge = useMemo(() => {
    if (verifyFeedback) {
      const uidLabel = verifyFeedback.maskedUid
        ? privacyMode
          ? maskUid(verifyFeedback.maskedUid)
          : verifyFeedback.maskedUid
        : ''
      if (verifyFeedback.ok) {
        const parts = ['验证有效']
        if (verifyFeedback.vipLevel) parts.push(verifyFeedback.vipLevel)
        if (uidLabel) parts.push(`UID ${uidLabel}`)
        if (verifyFeedback.latencyMs && verifyFeedback.latencyMs > 0) {
          parts.push(`${verifyFeedback.latencyMs}ms`)
        }
        return { ok: true, text: parts.join(' · ') }
      }
      return {
        ok: false,
        text: getPrivacySafeMessage(
          'Cookie 校验未通过，请重新测试或更新凭据',
          verifyFeedback.message,
          privacyMode,
        ),
      }
    }

    if (config?.cookie.configured && config.cookie.last_verified_ok === true) {
      const parts = ['上次验证有效']
      if (config.cookie.vip_level) parts.push(config.cookie.vip_level)
      if (displaySavedUid) parts.push(`UID ${displaySavedUid}`)
      return { ok: true, text: parts.join(' · ') }
    }

    if (config?.cookie.configured && config.cookie.last_verified_ok === false) {
      return { ok: false, text: '上次校验未通过，建议重新测试或更新 Cookie' }
    }

    return null
  }, [verifyFeedback, config, displaySavedUid, privacyMode])

  return (
    <>
      <CollapsiblePanel
        settingId="cloud-extract-cookie"
        scrollMarginClassName="scroll-mt-24 sm:scroll-mt-28"
        title="115 云端在线解压（可选 Cookie 通道）"
        summary="与官方 OpenAPI 令牌完全解耦，按需开启云端压缩包在线解压 · 即时生效"
        icon={<KeyRound className="w-4 h-4" />}
        badge={
          <span className="inline-flex flex-wrap items-center gap-1.5">
            <span
              className="inline-flex items-center text-xs font-medium px-2 py-0.5 rounded-full"
              style={{
                backgroundColor: 'var(--bg-subtle)',
                color: 'var(--text-secondary)',
                border: '1px solid var(--border-subtle)',
              }}
            >
              即时生效
            </span>
            {statusPill && (
              <span
                className="inline-flex items-center gap-1.5 text-xs font-medium px-2 py-0.5 rounded-full"
                style={{
                  backgroundColor: statusPill.bg,
                  color: statusPill.fg,
                  border: `1px solid ${statusPill.border}`,
                }}
              >
                <span
                  className="w-1.5 h-1.5 rounded-full shrink-0"
                  style={{ backgroundColor: statusPill.dot }}
                />
                {statusPill.label}
              </span>
            )}
          </span>
        }
        headerRight={
          <div className="flex items-center gap-2 shrink-0">
            {(loading || togglingEnabled || savingInterval) && (
              <span className="inline-flex items-center gap-1 text-xs" style={{ color: 'var(--accent)' }}>
                <Loader2
                  data-loading-spinner="true"
                  className="w-3.5 h-3.5 animate-spin shrink-0"
                />
                <span className="hidden sm:inline">{loading ? '加载中' : '保存中'}</span>
              </span>
            )}
            <EmeraldSwitch
              checked={Boolean(config?.enabled)}
              disabled={loading || !config || togglingEnabled}
              onChange={(next) => void handleToggleEnabled(next)}
              ariaLabel="启用或关闭 115 云端在线解压 Cookie 通道"
            />
          </div>
        }
        defaultOpen={false}
      >
        <div className="space-y-4">
        {/* 2. Persistent Amber Security & Risk Boundary Notice (>=12px) */}
        <div
          className="rounded-xl px-3.5 py-3 flex items-start gap-2.5 text-xs leading-relaxed"
          style={{
            backgroundColor: 'var(--warning-soft)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
          }}
        >
          <ShieldAlert className="w-4 h-4 shrink-0 mt-0.5" />
          <div className="space-y-1 min-w-0">
            <div className="font-semibold">安全与风控边界说明</div>
            <p style={{ color: 'var(--text-primary)' }}>
              本通道与官方 OpenAPI 令牌完全解耦，仅在您手动点击预览压缩包结构或发起云端在线解压时按需调用，并由后端强制执行全局单任务互斥锁与最小冷却间隔；Cookie 仅以{' '}
              <code className="font-mono font-semibold">0600</code> 权限独立存储于{' '}
              <code className="font-mono">config/115_cookie.json</code>（绝不写入{' '}
              <code className="font-mono">config.yaml</code> 或配置导出包），日志、审计与隐私模式下全链路脱敏。
            </p>
          </div>
        </div>

        {/* 3. Body: Error / Skeleton / LockedControlGuard Workspace */}
        {(loadError || (!loading && !config)) ? (
          <div
            role="alert"
            className="rounded-xl px-3.5 py-3 flex flex-wrap items-center justify-between gap-2 text-xs"
            style={{
              backgroundColor: 'var(--danger-soft)',
              border: '1px solid var(--danger-border)',
              color: 'var(--danger)',
            }}
          >
            <span className="font-medium">
              {loadError
                ? getPrivacySafeErrorMessage(loadError, '读取云端在线解压配置失败，请重试', privacyMode)
                : '115 云端在线解压配置尚未完成加载，请点击重试'}
            </span>
            <button
              type="button"
              onClick={() => void loadConfig(false)}
              className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
            >
              <RefreshCw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
              重试加载
            </button>
          </div>
        ) : loading && !config ? (
          <div className="space-y-3 py-1" aria-busy="true">
            <div className="h-10 rounded-xl animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
            <div className="h-28 rounded-xl animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
          </div>
        ) : config ? (
          <LockedControlGuard
            locked={!config.enabled}
            reason="当前已关闭「115 云端在线解压」开关，以下 Cookie 粘贴、冷却间隔与扫码配置已原生 inert 锁定防误触。"
            actionLabel="立即启用"
            onAction={() => void handleToggleEnabled(true)}
            className="space-y-4"
          >
            {/* Saved Credential Masked Summary Strip */}
            <div
              className="rounded-xl px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs"
              style={{
                backgroundColor: 'var(--bg-subtle)',
                border: '1px solid var(--border-subtle)',
              }}
            >
              {config.cookie.configured ? (
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 min-w-0">
                  <span className="inline-flex items-center gap-1.5 font-medium" style={{ color: 'var(--text-primary)' }}>
                    <CheckCircle2 className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--success)' }} />
                    已保存脱敏凭据
                  </span>
                  {displaySavedUid && (
                    <span className="font-mono tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                      UID: {displaySavedUid}
                    </span>
                  )}
                  {config.cookie.app_hint && (
                    <span
                      className="px-2 py-0.5 rounded-full text-xs"
                      style={{
                        backgroundColor: 'var(--bg-surface)',
                        color: 'var(--text-secondary)',
                        border: '1px solid var(--border-subtle)',
                      }}
                    >
                      {config.cookie.app_hint}
                    </span>
                  )}
                  {displayUserName && (
                    <span style={{ color: 'var(--text-secondary)' }}>{displayUserName}</span>
                  )}
                  {config.cookie.vip_level && (
                    <span
                      className="px-2 py-0.5 rounded-full text-xs font-medium"
                      style={{
                        backgroundColor: 'var(--accent-soft)',
                        color: 'var(--accent-ink)',
                        border: '1px solid var(--accent-border)',
                      }}
                    >
                      {config.cookie.vip_level}
                    </span>
                  )}
                  {config.cookie.cookie_file_mode && (
                    <span className="font-mono text-xs" style={{ color: 'var(--text-muted)' }}>
                      权限 {config.cookie.cookie_file_mode}
                    </span>
                  )}
                </div>
              ) : (
                <span style={{ color: 'var(--text-secondary)' }}>
                  尚未保存 Cookie 凭据，请选择下方「手动粘贴」或「115 扫码获取」完成配置。
                </span>
              )}
              <span className="text-xs shrink-0" style={{ color: 'var(--text-muted)' }}>
                仅覆盖写入 · 永不回显明文
              </span>
            </div>

            {/* Privacy Mode Inline Notice */}
            {privacyMode && (
              <div
                className="rounded-xl px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs"
                style={{
                  backgroundColor: 'var(--warning-soft)',
                  border: '1px solid var(--warning-border)',
                  color: 'var(--warning)',
                }}
              >
                <span className="inline-flex items-center gap-1.5">
                  <Lock className="w-3.5 h-3.5 shrink-0" />
                  <span>隐私脱敏模式已开启：UID 已打码，粘贴写入 Cookie 与发起扫码已临时锁定。</span>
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

            {/* Acquisition Mode Inline SegmentedControl */}
            <div className="space-y-1.5">
              <div className="text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                凭证获取方式
              </div>
              <div className="overflow-x-auto no-scrollbar pb-0.5">
                <SegmentedControl<AcquireMode>
                  ariaLabel="115 Cookie 获取方式"
                  size="sm"
                  value={acquireMode}
                  onChange={(next) => {
                    if (next === acquireMode) return
                    if (acquireMode === 'qr') {
                      const active = qrSessionRef.current
                      stopQrPolling()
                      setQrStarting(false)
                      if (active?.session_id && (active.status === 'waiting' || active.status === 'scanned')) {
                        void api.cancelCloudExtractQr(active.session_id).catch(() => {})
                      }
                      setQrSession(null)
                      setQrError(null)
                    } else if (next === 'qr') {
                      // Clear unsaved pasted cookie input when leaving paste mode
                      setCookieInput('')
                    }
                    setAcquireMode(next)
                  }}
                  options={[
                    {
                      value: 'paste',
                      label: '手动粘贴 Cookie（推荐）',
                      icon: <ClipboardPaste className="w-3.5 h-3.5" />,
                    },
                    {
                      value: 'qr',
                      label: '115 扫码获取 Cookie（可选）',
                      icon: <QrCode className="w-3.5 h-3.5" />,
                    },
                  ]}
                />
              </div>
            </div>

            {/* Mode A: Manual Paste Cookie */}
            {acquireMode === 'paste' && (
              <div className="space-y-4">
                <div className="space-y-1.5">
                  <label
                    htmlFor="em-cloud-extract-cookie-input"
                    className="block text-xs font-medium"
                    style={{ color: 'var(--text-primary)' }}
                  >
                    115 Web Cookie（需含 UID / CID / SEID，可选 KID）
                  </label>
                  <textarea
                    id="em-cloud-extract-cookie-input"
                    rows={3}
                    value={cookieInput}
                    readOnly={privacyMode}
                    disabled={privacyMode || savingCookie || testingCookie}
                    onChange={(e) => setCookieInput(e.target.value)}
                    placeholder="UID=123456_demo_****; CID=demo_****; SEID=demo_****; KID=demo_****"
                    spellCheck={false}
                    autoComplete="off"
                    className="em-input px-3 py-2.5 text-base sm:text-xs font-mono leading-relaxed resize-y disabled:opacity-55"
                  />
                  <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                    支持直接粘贴浏览器完整 Cookie 请求头、分号键值对或 JSON；后端自动提取核心字段并在线验证后原子覆盖写入{' '}
                    <code className="font-mono">0600</code> 独立文件，保存后自动清空输入框且绝不回显明文。
                  </p>
                </div>

                {/* Cooldown Interval Control (1-60s) */}
                <div
                  className="pt-3.5 flex flex-wrap items-center justify-between gap-3"
                  style={{ borderTop: '1px solid var(--border-subtle)' }}
                >
                  <div className="space-y-0.5 min-w-0 flex-1">
                    <label
                      htmlFor="em-cloud-extract-interval"
                      className="flex items-center gap-1.5 text-xs font-medium"
                      style={{ color: 'var(--text-primary)' }}
                    >
                      <Clock className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                      最小请求冷却间隔（秒）
                    </label>
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      限制云端解析与解压提交的最小间隔（1–60 秒，推荐 3–5 秒），降低高频风控概率。
                    </p>
                  </div>
                  <div className="flex flex-wrap items-center gap-2 shrink-0">
                    <input
                      id="em-cloud-extract-interval"
                      type="number"
                      min={1}
                      max={60}
                      value={intervalInput}
                      disabled={savingInterval}
                      onChange={(e) => setIntervalInput(e.target.value)}
                      onBlur={() => void handleSaveInterval()}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault()
                          void handleSaveInterval()
                        }
                      }}
                      className="em-input !w-20 h-9 px-2.5 text-center text-base sm:text-xs font-mono tabular-nums"
                    />
                    <div className="flex items-center gap-1">
                      {INTERVAL_PRESETS.map((sec) => {
                        const active = config.min_interval_seconds === sec
                        return (
                          <button
                            key={sec}
                            type="button"
                            disabled={savingInterval}
                            onClick={() => void handleSaveInterval(sec)}
                            className="h-8 px-2.5 rounded-lg text-xs font-mono tabular-nums transition-[background-color,border-color,transform] active:scale-[0.97] disabled:opacity-50"
                            style={{
                              backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-subtle)',
                              color: active ? 'var(--accent-ink)' : 'var(--text-secondary)',
                              border: `1px solid ${active ? 'var(--accent)' : 'var(--border-control)'}`,
                            }}
                          >
                            {sec}s
                          </button>
                        )
                      })}
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* Mode B: 3A QR Code Login */}
            {acquireMode === 'qr' && (
              <div className="space-y-4">
                {/* 5-Slot Inline SegmentedControl (Never <select>) */}
                <div className="space-y-2">
                  <div className="text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                    115 客户端登录槽位
                  </div>
                  <div className="overflow-x-auto no-scrollbar pb-0.5">
                    <SegmentedControl<CloudExtractQrApp>
                      ariaLabel="115 扫码登录客户端槽位"
                      size="sm"
                      disabled={qrStarting}
                      value={qrApp}
                      onChange={(next) => void handleSelectQrApp(next)}
                      options={QR_SLOT_SEGMENTS}
                    />
                  </div>

                  {/* Dynamic Info / Warning Callout */}
                  <div
                    role={selectedQrMeta.risk_level === 'high' ? 'alert' : 'note'}
                    className="rounded-xl px-3.5 py-2.5 flex items-start gap-2 text-xs leading-relaxed"
                    style={{
                      backgroundColor: calloutStyle.bg,
                      border: `1px solid ${calloutStyle.border}`,
                      color: calloutStyle.fg,
                    }}
                  >
                    <CalloutIcon className="w-4 h-4 shrink-0 mt-0.5" />
                    <div className="space-y-0.5 min-w-0">
                      <span className="font-semibold">{selectedQrMeta.label}：</span>
                      <span style={{ color: 'var(--text-primary)' }}>{selectedQrMeta.risk_hint}</span>
                    </div>
                  </div>
                </div>

                {/* Fixed 242x242 QrSafeFrame + Guidance & Controls (Zero CLS) */}
                <div className="flex flex-col sm:flex-row items-center sm:items-start gap-5 pt-1">
                  {qrStarting || qrSession || qrError ? (
                    <QrSafeFrame
                      size={208}
                      state={qrFrameState}
                      src={qrSession?.qr_data_url}
                      alt="115 云端解压 Cookie 扫码二维码"
                      loadingLabel="正在向 115 请求临时二维码…"
                      errorMessage={getPrivacySafeMessage(
                        '二维码已过期或获取失败，请重新生成',
                        qrError || qrSession?.message,
                        privacyMode,
                      )}
                      onRetry={() => void handleStartQr()}
                      retrying={qrStarting}
                    />
                  ) : (
                    <div
                      className="rounded-2xl p-5 flex flex-col items-center justify-center gap-2.5 text-center shrink-0"
                      style={{
                        width: '242px',
                        height: '242px',
                        backgroundColor: 'var(--bg-subtle)',
                        border: '1px dashed var(--border-control)',
                        color: 'var(--text-secondary)',
                      }}
                    >
                      <QrCode className="w-10 h-10" style={{ color: 'var(--text-muted)' }} />
                      <div className="text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                        固定纯白防反色扫码框
                      </div>
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        点击右侧「生成扫码二维码」发起临时会话
                      </p>
                    </div>
                  )}

                  <div className="flex-1 min-w-0 w-full space-y-3.5">
                    <div className="space-y-1.5">
                      <div className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                        扫码操作指引
                      </div>
                      <ol
                        className="list-decimal list-inside space-y-1 text-xs leading-relaxed"
                        style={{ color: 'var(--text-secondary)' }}
                      >
                        <li>优先选择 <code className="font-mono">alipaymini</code> 槽位，避免顶掉浏览器网页端并降低 IP 异常触发。</li>
                        <li>点击下方「生成扫码二维码」，使用手机 115 App 扫描左侧纯白区域二维码。</li>
                        <li>在手机端确认登录后，系统自动脱敏并写入 <code className="font-mono">0600</code> 独立凭据。</li>
                      </ol>
                    </div>

                    {/* Live QR Session Status Banner */}
                    {qrSession && (
                      <div
                        role={
                          qrSession.status === 'error' || qrSession.status === 'expired'
                            ? 'alert'
                            : 'status'
                        }
                        className="rounded-xl px-3 py-2.5 flex items-start gap-2 text-xs leading-relaxed"
                        style={
                          qrSession.status === 'authorized'
                            ? {
                                backgroundColor: 'var(--success-soft)',
                                border: '1px solid var(--success-border)',
                                color: 'var(--success)',
                              }
                            : qrSession.status === 'error' || qrSession.status === 'expired'
                            ? {
                                backgroundColor: 'var(--danger-soft)',
                                border: '1px solid var(--danger-border)',
                                color: 'var(--danger)',
                              }
                            : qrSession.status === 'scanned'
                            ? {
                                backgroundColor: 'var(--warning-soft)',
                                border: '1px solid var(--warning-border)',
                                color: 'var(--warning)',
                              }
                            : {
                                backgroundColor: 'var(--info-soft)',
                                border: '1px solid var(--info-border)',
                                color: 'var(--info)',
                              }
                        }
                      >
                        {qrSession.status === 'authorized' ? (
                          <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5" />
                        ) : qrSession.status === 'error' || qrSession.status === 'expired' ? (
                          <XCircle className="w-4 h-4 shrink-0 mt-0.5" />
                        ) : (
                          <Loader2
                            data-loading-spinner="true"
                            className="w-4 h-4 shrink-0 mt-0.5 animate-spin"
                          />
                        )}
                        <span className="min-w-0">
                          {getPrivacySafeMessage(
                            qrSession.status === 'authorized'
                              ? '扫码成功，Cookie 已加密保存'
                              : qrSession.status === 'scanned'
                              ? '已扫码，请在手机 115 App 确认'
                              : qrSession.status === 'waiting'
                              ? '等待手机 115 App 扫描二维码'
                              : '扫码会话异常或已失效，请重新生成',
                            qrSession.message,
                            privacyMode,
                          )}
                        </span>
                      </div>
                    )}

                    {/* QR Action Buttons (Single Solid Primary CTA when idle) */}
                    <div className="flex flex-wrap items-center gap-2">
                      {!qrIsActive ? (
                        <button
                          type="button"
                          disabled={qrStarting || privacyMode}
                          onClick={() => void handleStartQr()}
                          className="em-btn-primary h-9 min-w-[144px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                        >
                          {qrStarting ? (
                            <Loader2
                              data-loading-spinner="true"
                              className="w-3.5 h-3.5 animate-spin shrink-0"
                            />
                          ) : (
                            <QrCode className="w-3.5 h-3.5 shrink-0" />
                          )}
                          <span>
                            {qrStarting
                              ? '生成中…'
                              : qrSession
                              ? '重新生成二维码'
                              : '生成扫码二维码'}
                          </span>
                        </button>
                      ) : (
                        <>
                          <button
                            type="button"
                            disabled={qrCancelling}
                            onClick={() => void handleCancelQr()}
                            className="em-btn-secondary h-9 px-3.5 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                          >
                            {qrCancelling ? (
                              <Loader2
                                data-loading-spinner="true"
                                className="w-3.5 h-3.5 animate-spin shrink-0"
                              />
                            ) : (
                              <XCircle className="w-3.5 h-3.5 shrink-0" />
                            )}
                            <span>{qrCancelling ? '取消中…' : '取消扫码'}</span>
                          </button>
                          <button
                            type="button"
                            disabled={qrStarting || privacyMode}
                            onClick={() => void handleStartQr()}
                            className="em-btn-secondary h-9 px-3.5 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
                          >
                            <RefreshCw className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                            <span>刷新二维码</span>
                          </button>
                        </>
                      )}
                      <span className="text-xs tabular-nums" style={{ color: 'var(--text-muted)' }}>
                        会话有效期 180 秒
                      </span>
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* Verification Error Alert (high contrast when failed) */}
            {footerStatusBadge && !footerStatusBadge.ok && (
              <div
                role="alert"
                className="rounded-xl px-3.5 py-2.5 flex items-start gap-2 text-xs leading-relaxed"
                style={{
                  backgroundColor: 'var(--danger-soft)',
                  border: '1px solid var(--danger-border)',
                  color: 'var(--danger)',
                }}
              >
                <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                <span>{footerStatusBadge.text}</span>
              </div>
            )}

            {/* 4. Action Footer: 1 Solid Primary (in Paste mode) + Secondary Test + Soft-Danger Clear + Right Verification Pill */}
            <div
              className="pt-4 flex flex-wrap items-center justify-between gap-3"
              style={{ borderTop: '1px solid var(--border-subtle)' }}
            >
              <div className="flex flex-wrap items-center gap-2">
                {acquireMode === 'paste' && (
                  <button
                    type="button"
                    disabled={
                      privacyMode ||
                      !cookieInput.trim() ||
                      savingCookie ||
                      testingCookie ||
                      clearingCookie
                    }
                    onClick={() => void handleSaveCookie()}
                    className="em-btn-primary h-9 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                  >
                    {savingCookie && (
                      <Loader2
                        data-loading-spinner="true"
                        className="w-3.5 h-3.5 animate-spin shrink-0"
                      />
                    )}
                    <span>{savingCookie ? '校验保存中…' : '保存 Cookie'}</span>
                  </button>
                )}

                <button
                  type="button"
                  disabled={
                    testingCookie ||
                    savingCookie ||
                    clearingCookie ||
                    (!config.cookie.configured && (acquireMode !== 'paste' || privacyMode || !cookieInput.trim()))
                  }
                  onClick={() => void handleTestCookie()}
                  className="em-btn-secondary h-9 min-w-[132px] px-3.5 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  {testingCookie ? (
                    <Loader2
                      data-loading-spinner="true"
                      className="w-3.5 h-3.5 animate-spin shrink-0"
                      style={{ color: 'var(--accent)' }}
                    />
                  ) : (
                    <RefreshCw className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                  )}
                  <span>{testingCookie ? '正在测试…' : '测试 Cookie 有效性'}</span>
                </button>

                <button
                  type="button"
                  disabled={!config.cookie.configured || isBusy}
                  onClick={() => setConfirmClearOpen(true)}
                  className="em-btn-danger h-9 px-3.5 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  <Trash2 className="w-3.5 h-3.5 shrink-0" />
                  <span>清除 Cookie</span>
                </button>
              </div>

              {footerStatusBadge && footerStatusBadge.ok && (
                <div
                  className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium tabular-nums"
                  style={{
                    backgroundColor: 'var(--success-soft)',
                    color: 'var(--success)',
                    border: '1px solid var(--success-border)',
                  }}
                >
                  <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                  <span>{footerStatusBadge.text}</span>
                </div>
              )}
            </div>
          </LockedControlGuard>
        ) : null}
        </div>
      </CollapsiblePanel>

      <DangerConfirmModal
        open={confirmClearOpen}
        title="清除已保存的 115 Cookie 凭据"
        description="确认后将永久删除本地独立凭据文件，云端在线解压预览与解压功能将暂停可用。"
        targetLabel="config/115_cookie.json (0600)"
        consequences={[
          '立即删除本地存储的 115 Web Cookie（UID / CID / SEID / KID）',
          '「网盘浏览与云解压」中的压缩包预览与在线解压将不可用，直至重新配置',
          '官方 OpenAPI 令牌、离线下载任务与网盘目录浏览完全不受影响',
        ]}
        confirmLabel="确认清除 Cookie"
        loadingLabel="清除中…"
        tone="danger"
        loading={clearingCookie}
        onConfirm={handleConfirmClearCookie}
        onCancel={() => setConfirmClearOpen(false)}
      />
    </>
  )
}
