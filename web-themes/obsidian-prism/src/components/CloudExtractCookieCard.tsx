import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Info,
  KeyRound,
  Loader2,
  Lock,
  QrCode,
  RefreshCw,
  Save,
  ShieldAlert,
  ShieldCheck,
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
  toastPrivacyMessage,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { PrismSwitch } from './PrismSwitch'

type AcquireMode = 'manual' | 'qr'

const FALLBACK_QR_OPTIONS: CloudExtractQrAppOption[] = [
  {
    app: 'alipaymini',
    ssoent: 'R2',
    label: '支付宝小程序（推荐）',
    recommended: true,
    risk_level: 'low',
    risk_hint: '独立小程序槽位，避免顶掉浏览器网页端并显著降低「IP登录异常」触发，不影响手机 App 与官方 OpenAPI 令牌。',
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
    risk_hint: '独立电视端槽位，不与网页端互顶，适合长期后台挂载。',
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
    risk_hint: '会顶掉浏览器网页端登录，且服务器/代理 IP 极易触发「IP登录异常」（通常需次日零点解禁）。',
  },
]

const QR_SLOT_SEGMENTS: Array<{ value: CloudExtractQrApp; label: string }> = [
  { value: 'alipaymini', label: 'alipaymini（推荐）' },
  { value: 'wechatmini', label: 'wechatmini' },
  { value: 'tv', label: 'tv' },
  { value: 'qandroid', label: 'qandroid' },
  { value: 'web', label: 'web' },
]

const COOLDOWN_PRESETS = [2, 3, 5, 10]

function stripLeadingEmoji(text: string): string {
  return text.replace(/^[\u2600-\u27BF\uFE0F\s]+/, '').trim()
}

interface VerifyFeedback {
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

  // Mode & inputs
  const [acquireMode, setAcquireMode] = useState<AcquireMode>('manual')
  const [rawCookie, setRawCookie] = useState('')
  const [cooldownInput, setCooldownInput] = useState('3')
  const [selectedQrApp, setSelectedQrApp] = useState<CloudExtractQrApp>('alipaymini')

  // Single-flight action locks
  const [togglingEnabled, setTogglingEnabled] = useState(false)
  const [savingCooldown, setSavingCooldown] = useState(false)
  const [savingCookie, setSavingCookie] = useState(false)
  const [testingCookie, setTestingCookie] = useState(false)
  const [clearingCookie, setClearingCookie] = useState(false)
  const [confirmClearOpen, setConfirmClearOpen] = useState(false)

  // Latest test / save verification feedback
  const [verifyFeedback, setVerifyFeedback] = useState<VerifyFeedback | null>(null)

  // 3A QR login session state + recursive setTimeout generation guard
  const [qrSession, setQrSession] = useState<CloudExtractQrSession | null>(null)
  const [qrStarting, setQrStarting] = useState(false)
  const [qrCancelling, setQrCancelling] = useState(false)
  const [qrError, setQrError] = useState<string | null>(null)
  const qrPollTimerRef = useRef<number | null>(null)
  const qrPollGenRef = useRef(0)
  const qrSessionRef = useRef<CloudExtractQrSession | null>(null)
  qrSessionRef.current = qrSession

  const stopQrPolling = useCallback(() => {
    qrPollGenRef.current += 1
    if (qrPollTimerRef.current !== null) {
      window.clearTimeout(qrPollTimerRef.current)
      qrPollTimerRef.current = null
    }
    // P1-R01: Always unlock qrStarting when polling/session is cancelled or reset
    setQrStarting(false)
  }, [])

  const loadSeqRef = useRef(0)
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
          // P1-01B: Never strand the card in { config: null, loading: false, loadError: null }
          // if an unrelated write landed during initial load — schedule one bounded fresh read.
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
        setCooldownInput(String(res.min_interval_seconds ?? 3))
        setSelectedQrApp(res.qr_app || 'alipaymini')
      } catch (err: any) {
        if (seq !== loadSeqRef.current || startEpoch !== getClientCacheEpoch()) return
        const msg = err?.message || '读取 115 云端在线解压配置失败'
        setLoadError(msg)
      } finally {
        if (seq === loadSeqRef.current && !silent) {
          setLoading(false)
        }
      }
    },
    [applyConfigUpdate],
  )

  useEffect(() => {
    void loadConfig(false)
    return () => {
      stopQrPolling()
      const active = qrSessionRef.current
      if (active?.session_id && (active.status === 'waiting' || active.status === 'scanned')) {
        void api.cancelCloudExtractQr(active.session_id).catch(() => {})
      }
    }
  }, [loadConfig, stopQrPolling])

  // Clear unsaved cookie input when privacy mode turns ON
  useEffect(() => {
    if (privacyMode) {
      setRawCookie('')
    }
  }, [privacyMode])

  const cancelActiveQrIfAny = useCallback(
    async (silent = true) => {
      stopQrPolling()
      const current = qrSessionRef.current
      const sid = current?.session_id
      const isLive = current?.status === 'waiting' || current?.status === 'scanned'
      setQrSession(null)
      setQrError(null)
      if (!sid || !isLive) return

      try {
        const res = await api.cancelCloudExtractQr(sid)
        if (!silent) {
          if (res?.cancelled) {
            toast.info('已取消扫码会话，原有凭据不受影响')
          } else {
            toast.warning('服务端未确认取消该扫码会话（可能已过期或已完成），已清理本地二维码')
            void loadConfig(true)
          }
        }
      } catch (err: any) {
        if (!silent) {
          toast.warning(
            `${getPrivacySafeErrorMessage(err, '取消扫码请求未送达服务端')}，已停止本地轮询并清理二维码`,
          )
        }
      }
    },
    [stopQrPolling, loadConfig],
  )

  const handleToggleEnabled = async (next: boolean) => {
    if (togglingEnabled || !config) return
    const startEpoch = getClientCacheEpoch()
    setTogglingEnabled(true)
    try {
      if (!next) {
        await cancelActiveQrIfAny(true)
      }
      const updated = await api.updateCloudExtractConfig({ enabled: next })
      applyConfigUpdate(updated, true, startEpoch)
      toast.success(next ? '已启用 115 云端在线解压通道' : '已关闭 115 云端在线解压通道')
    } catch (err: any) {
      toastPrivacyError(err, '切换云端解压开关失败')
    } finally {
      setTogglingEnabled(false)
    }
  }

  const parsedCooldown = useMemo(() => {
    const n = Number(cooldownInput)
    if (!Number.isFinite(n)) return null
    const rounded = Math.floor(n)
    if (rounded < 1 || rounded > 60) return null
    return rounded
  }, [cooldownInput])

  const cooldownDirty =
    Boolean(config) &&
    parsedCooldown !== null &&
    parsedCooldown !== config!.min_interval_seconds

  const handleSaveCooldown = async (targetSeconds?: number): Promise<boolean> => {
    if (!config || savingCooldown) return false
    const sec = targetSeconds ?? parsedCooldown
    if (sec === null || sec < 1 || sec > 60) {
      toast.error('最小请求冷却间隔须为 1–60 秒之间的整数')
      return false
    }
    const startEpoch = getClientCacheEpoch()
    setSavingCooldown(true)
    try {
      const updated = await api.updateCloudExtractConfig({ min_interval_seconds: sec })
      applyConfigUpdate(updated, true, startEpoch)
      setCooldownInput(String(updated.min_interval_seconds))
      toast.success(`最小请求冷却间隔已更新为 ${updated.min_interval_seconds} 秒`)
      return true
    } catch (err: any) {
      toastPrivacyError(err, '更新冷却间隔失败')
      return false
    } finally {
      setSavingCooldown(false)
    }
  }

  const applyVerifyResponse = (res: ManageCloudExtractCookieResponse) => {
    setVerifyFeedback({
      ok: Boolean(res.ok && res.valid !== false),
      message: res.message,
      maskedUid: res.masked_uid || res.cookie?.masked_uid,
      vipLevel: res.vip_level || res.cookie?.vip_level,
      userName: res.user_name || res.cookie?.user_name,
      latencyMs: res.latency_ms,
    })
    setConfig((prev) => (prev ? { ...prev, cookie: res.cookie } : prev))
  }

  const handleSaveCookie = async () => {
    if (savingCookie || testingCookie || privacyMode) return
    const trimmed = rawCookie.trim()

    // If cookie textarea is empty but cooldown interval changed, persist cooldown cleanly
    if (!trimmed) {
      if (cooldownDirty) {
        await handleSaveCooldown()
        return
      }
      toast.error('请先粘贴包含 UID / CID / SEID 的 115 Cookie（留空不会清除现有凭据）')
      return
    }

    const startEpoch = getClientCacheEpoch()
    setSavingCookie(true)
    try {
      // Sync cooldown first if modified
      if (cooldownDirty && parsedCooldown !== null) {
        const updatedCfg = await api.updateCloudExtractConfig({
          min_interval_seconds: parsedCooldown,
        })
        applyConfigUpdate(updatedCfg, true, startEpoch)
      }
      const res = await api.manageCloudExtractCookie({
        action: 'save',
        cookie: trimmed,
        verify: true,
      })
      bumpConfigWriteVersion()
      applyVerifyResponse(res)
      // Always clear pasted plaintext immediately after successful write
      setRawCookie('')
      toastPrivacyMessage('success', '115 Cookie 校验通过并已以 0600 权限保存', res.message)
    } catch (err: any) {
      const msg = err?.message || '保存 115 Cookie 失败'
      setVerifyFeedback({ ok: false, message: msg })
      toastPrivacyError(err, '保存 115 Cookie 失败')
    } finally {
      setSavingCookie(false)
    }
  }

  const handleTestCookie = async () => {
    if (testingCookie || savingCookie) return
    // In QR mode, NEVER use hidden/stale pasted cookie text — only test the saved credential
    const trimmed = acquireMode === 'manual' && !privacyMode ? rawCookie.trim() : ''
    if (!trimmed && !config?.cookie?.configured) {
      toast.error(
        acquireMode === 'qr'
          ? '当前尚未保存 Cookie，请先完成扫码后再测试'
          : '请先粘贴 Cookie 或先通过扫码保存后再测试',
      )
      return
    }

    setTestingCookie(true)
    try {
      const res = await api.manageCloudExtractCookie({
        action: 'test',
        cookie: trimmed || undefined,
        dry_run: true,
      })
      applyVerifyResponse(res)
      if (res.ok && res.valid !== false) {
        toastPrivacyMessage('success', 'Cookie 有效性测试通过', res.message)
      } else {
        toastPrivacyError(res.message ? new Error(res.message) : null, 'Cookie 无效或已过期')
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
      const res = await api.manageCloudExtractCookie({ action: 'clear' })
      bumpConfigWriteVersion()
      stopQrPolling()
      setQrSession(null)
      setQrError(null)
      setConfig((prev) => (prev ? { ...prev, cookie: res.cookie } : prev))
      setRawCookie('')
      setVerifyFeedback(null)
      setConfirmClearOpen(false)
      toastPrivacyMessage('success', '已清除本地 115 Cookie 凭据', res.message)
    } catch (err: any) {
      toastPrivacyError(err, '清除 Cookie 失败')
    } finally {
      setClearingCookie(false)
    }
  }

  const handleSelectQrSlot = async (nextApp: CloudExtractQrApp) => {
    if (nextApp === selectedQrApp) return
    setSelectedQrApp(nextApp)
    if (qrSessionRef.current || qrStarting) {
      await cancelActiveQrIfAny(true)
      setQrStarting(false)
    }
    const startEpoch = getClientCacheEpoch()
    try {
      const updated = await api.updateCloudExtractConfig({ qr_app: nextApp })
      applyConfigUpdate(updated, true, startEpoch)
    } catch (err: any) {
      toastPrivacyError(err, '切换扫码槽位失败')
    }
  }

  const scheduleQrPoll = useCallback(
    (sessionId: string, gen: number) => {
      qrPollTimerRef.current = window.setTimeout(async () => {
        if (gen !== qrPollGenRef.current) return
        try {
          const st = await api.getCloudExtractQrStatus(sessionId)
          if (gen !== qrPollGenRef.current) return
          setQrSession(st)

          if (st.status === 'waiting' || st.status === 'scanned') {
            scheduleQrPoll(sessionId, gen)
            return
          }

          if (st.status === 'authorized') {
            bumpConfigWriteVersion()
            setQrError(null)
            setVerifyFeedback({
              ok: true,
              message: st.message || '扫码获取 Cookie 成功并已加密保存',
              maskedUid: st.masked_uid,
              vipLevel: st.vip_level,
              userName: st.user_name,
            })
            toastPrivacyMessage('success', '扫码成功，115 Cookie 已以 0600 权限落盘', st.message)
            await loadConfig(true)
            return
          }

          // expired / error / cancelled
          setQrError(st.message || '扫码会话已结束，请重新生成二维码')
        } catch (err: any) {
          if (gen !== qrPollGenRef.current) return
          setQrError(err?.message || '轮询扫码状态失败，请重新生成二维码')
        }
      }, 1800)
    },
    [loadConfig],
  )

  const handleStartQr = async () => {
    if (qrStarting || privacyMode || !config?.enabled) return
    stopQrPolling()
    const gen = qrPollGenRef.current
    setQrStarting(true)
    setQrError(null)
    try {
      const sess = await api.startCloudExtractQr(selectedQrApp)
      if (gen !== qrPollGenRef.current) {
        // User left QR mode / disabled channel / unmounted while start request was in flight
        if (sess?.session_id) {
          void api.cancelCloudExtractQr(sess.session_id).catch(() => {})
        }
        return
      }
      setQrSession(sess)
      scheduleQrPoll(sess.session_id, gen)
    } catch (err: any) {
      if (gen !== qrPollGenRef.current) return
      const msg = err?.message || '生成 115 扫码二维码失败'
      setQrError(msg)
      setQrSession(null)
      toastPrivacyError(err, '生成 115 扫码二维码失败')
    } finally {
      if (gen === qrPollGenRef.current) {
        setQrStarting(false)
      }
    }
  }

  const handleCancelQr = async () => {
    if (qrCancelling) return
    setQrCancelling(true)
    try {
      await cancelActiveQrIfAny(false)
    } finally {
      setQrCancelling(false)
    }
  }

  const qrOptions = useMemo(
    () => (config?.qr_app_options && config.qr_app_options.length > 0 ? config.qr_app_options : FALLBACK_QR_OPTIONS),
    [config],
  )

  const activeQrMeta = useMemo(
    () => qrOptions.find((o) => o.app === selectedQrApp) || FALLBACK_QR_OPTIONS[0],
    [qrOptions, selectedQrApp],
  )

  const isBusyHeader = loading || togglingEnabled || savingCooldown || savingCookie || testingCookie || clearingCookie
  const cookieSummary = config?.cookie
  const isQrLive = Boolean(qrSession && (qrSession.status === 'waiting' || qrSession.status === 'scanned'))

  const statusPill = useMemo(() => {
    if (!config) return null
    if (!config.enabled) {
      return {
        label: config.cookie.configured ? '默认关闭 · 已存凭据' : '默认关闭',
        bg: 'var(--bg-subtle)',
        fg: 'var(--text-secondary)',
        border: 'var(--border-control)',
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
        label: '已启用 · 凭据异常',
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
      label: '已启用 · 待校验',
      bg: 'var(--info-soft)',
      fg: 'var(--info)',
      border: 'var(--info-border)',
      dot: 'var(--info)',
    }
  }, [config])

  const displayUid = (uid?: string | null) => {
    const val = String(uid || '').trim()
    if (!val) return ''
    return privacyMode ? maskUid(val) : val
  }

  const displayName = (name?: string | null) => {
    const val = String(name || '').trim()
    if (!val) return ''
    return privacyMode ? maskAccount(val) : val
  }

  const qrNoticeTone =
    activeQrMeta.risk_level === 'high'
      ? {
          bg: 'var(--danger-soft)',
          border: 'var(--danger-border)',
          fg: 'var(--danger)',
          Icon: AlertTriangle,
        }
      : activeQrMeta.risk_level === 'medium'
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

  const QrNoticeIcon = qrNoticeTone.Icon

  return (
    <>
      <CollapsiblePanel
        settingId="cloud-extract-cookie"
        scrollMarginClassName="scroll-mt-24"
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
                className="inline-flex items-center gap-1.5 text-xs font-medium px-2.5 py-0.5 rounded-full"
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
            {isBusyHeader && (
              <span className="inline-flex items-center gap-1 text-xs" style={{ color: 'var(--accent)' }}>
                <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                <span className="hidden sm:inline">{loading ? '加载中' : '处理中'}</span>
              </span>
            )}
            <PrismSwitch
              checked={Boolean(config?.enabled)}
              disabled={loading || !config || togglingEnabled}
              onChange={(next) => void handleToggleEnabled(next)}
              ariaLabel="启用或关闭 115 云端在线解压 Cookie 通道"
            />
          </div>
        }
        defaultOpen={false}
      >
        <div className="space-y-5">
      {/* Persistent Amber Risk & Security Boundary Banner (>=12px) */}
      <div
        role="note"
        className="rounded-xl px-3.5 py-3 flex items-start gap-2.5 text-xs leading-relaxed"
        style={{
          backgroundColor: 'var(--warning-soft)',
          border: '1px solid var(--warning-border)',
        }}
      >
        <ShieldAlert className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--warning)' }} />
        <div className="space-y-1 min-w-0">
          <div className="font-semibold" style={{ color: 'var(--warning)' }}>
            安全与风控边界说明
          </div>
          <p style={{ color: 'var(--text-primary)' }}>
            本通道与 115 官方 OpenAPI <strong>完全解耦</strong>，仅在手动预览压缩包或执行云端解压时按需调用，受<strong>全局单任务互斥锁</strong>与<strong>最小请求冷却间隔</strong>保护；凭据以 <code className="font-mono font-semibold">0600</code> 权限独立存储于 <code className="font-mono">config/115_cookie.json</code>，绝不写入 <code className="font-mono">config.yaml</code> 配置导出，并在日志、MCP 与隐私脱敏模式下全链路脱敏。
          </p>
        </div>
      </div>

      {/* Loading / Error / Content */}
      {(loadError || !loading) && !config ? (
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
            className="prism-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
          >
            <RefreshCw className="w-3.5 h-3.5" />
            重试加载
          </button>
        </div>
      ) : loading && !config ? (
        <div className="space-y-3 py-1" aria-busy="true" aria-label="正在加载云端解压配置">
          <div className="prism-skeleton h-10 w-64 rounded-xl" />
          <div className="prism-skeleton h-28 w-full rounded-xl" />
        </div>
      ) : config ? (
        <LockedControlGuard
          locked={!config.enabled}
          reason="当前已关闭「115 云端在线解压」开关，以下 Cookie 凭据、冷却间隔与扫码配置已原生锁定（inert），开启后即可配置。"
          actionLabel="立即启用"
          onAction={() => void handleToggleEnabled(true)}
          className="space-y-4"
        >
          {/* Saved Cookie Sanitized Summary Strip */}
          {cookieSummary?.configured && (
            <div
              className="rounded-xl px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs"
              style={{
                backgroundColor: 'var(--bg-subtle)',
                border: '1px solid var(--border-subtle)',
              }}
            >
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 min-w-0">
                <span className="inline-flex items-center gap-1.5 font-medium" style={{ color: 'var(--text-primary)' }}>
                  <ShieldCheck className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--success)' }} />
                  已保存脱敏凭据
                </span>
                {cookieSummary.masked_uid && (
                  <span className="font-mono tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                    UID: <strong style={{ color: 'var(--text-primary)' }}>{displayUid(cookieSummary.masked_uid)}</strong>
                  </span>
                )}
                {cookieSummary.user_name && (
                  <span style={{ color: 'var(--text-secondary)' }}>
                    {displayName(cookieSummary.user_name)}
                  </span>
                )}
                {cookieSummary.vip_level && (
                  <span
                    className="px-2 py-0.5 rounded-full text-xs font-medium"
                    style={{
                      backgroundColor: 'var(--accent-soft)',
                      color: 'var(--accent)',
                      border: '1px solid var(--accent-border)',
                    }}
                  >
                    {cookieSummary.vip_level}
                  </span>
                )}
                {cookieSummary.app_hint && (
                  <span style={{ color: 'var(--text-secondary)' }}>
                    来源：{cookieSummary.app_hint}
                  </span>
                )}
                {cookieSummary.cookie_file_mode && (
                  <span className="font-mono text-xs" style={{ color: 'var(--text-muted)' }}>
                    权限 {cookieSummary.cookie_file_mode.replace(/^0o/, '0')}
                  </span>
                )}
              </div>
              {cookieSummary.last_verified_text && (
                <span className="inline-flex items-center gap-1 font-mono text-xs tabular-nums shrink-0" style={{ color: 'var(--text-muted)' }}>
                  <Clock className="w-3 h-3" />
                  上次校验 {cookieSummary.last_verified_text}
                </span>
              )}
            </div>
          )}

          {/* Privacy Mode Notice */}
          {privacyMode && (
            <div
              className="rounded-xl px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs"
              style={{
                backgroundColor: 'var(--warning-soft)',
                border: '1px solid var(--warning-border)',
                color: 'var(--warning)',
              }}
            >
              <span className="inline-flex items-center gap-1.5 font-medium">
                <Lock className="w-3.5 h-3.5 shrink-0" />
                隐私脱敏模式已开启：UID 已二次掩码，已锁定粘贴明文 Cookie 与发起扫码登录操作。
              </span>
              <button
                type="button"
                onClick={() => setPrivacyMode(false)}
                className="min-h-[28px] px-2.5 py-1 rounded-lg text-xs font-medium shrink-0 cursor-pointer transition-transform active:scale-[0.97]"
                style={{
                  backgroundColor: 'var(--bg-surface)',
                  color: 'var(--accent)',
                  border: '1px solid var(--border-control)',
                }}
              >
                关闭隐私模式
              </button>
            </div>
          )}

          {/* Acquisition Mode Inline SegmentedControl */}
          <div className="space-y-2">
            <span className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
              凭据获取方式
            </span>
            <div className="overflow-x-auto no-scrollbar max-w-full pb-0.5">
              <SegmentedControl<AcquireMode>
                ariaLabel="Cookie 凭据获取方式"
                size="sm"
                value={acquireMode}
                onChange={(next) => {
                  if (next === acquireMode) return
                  if (acquireMode === 'qr') {
                    setQrStarting(false)
                    void cancelActiveQrIfAny(true)
                  } else if (next === 'qr') {
                    // Switching to QR mode clears any unsaved pasted cookie text so tests never use hidden stale input
                    setRawCookie('')
                  }
                  setAcquireMode(next)
                }}
                options={[
                  { value: 'manual', label: '手动粘贴 Cookie（推荐）' },
                  { value: 'qr', label: '115 扫码获取 Cookie（可选）' },
                ]}
              />
            </div>
          </div>

          {/* Mode A: Manual Cookie Paste Pane */}
          {acquireMode === 'manual' && (
            <div
              className="rounded-xl p-4 space-y-4"
              style={{
                backgroundColor: 'var(--bg-subtle)',
                border: '1px solid var(--border-subtle)',
              }}
            >
              <div className="space-y-1.5">
                <label
                  htmlFor="cloud-extract-cookie-input"
                  className="block text-xs font-semibold"
                  style={{ color: 'var(--text-primary)' }}
                >
                  115 Web Cookie（至少含 UID / CID / SEID，建议含 KID）
                </label>
                <textarea
                  id="cloud-extract-cookie-input"
                  rows={3}
                  spellCheck={false}
                  disabled={privacyMode || savingCookie}
                  value={rawCookie}
                  onChange={(e) => setRawCookie(e.target.value)}
                  placeholder="UID=123456_demo_****; CID=demo_****; SEID=demo_****; KID=demo_****"
                  className="prism-input px-3.5 py-2.5 text-base sm:text-xs font-mono leading-relaxed resize-y disabled:opacity-50"
                />
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  仅支持覆盖写入，保存后绝不回显明文；支持直接粘贴浏览器 <code className="font-mono">Cookie:</code> 请求头、分号键值对或 JSON 对象。留空不会清除已有凭据。
                </p>
              </div>

              {/* Minimum Request Cooldown Interval (1–60s) */}
              <div
                className="pt-3.5 flex flex-wrap items-center justify-between gap-3"
                style={{ borderTop: '1px solid var(--border-subtle)' }}
              >
                <div className="space-y-0.5 min-w-0">
                  <label
                    htmlFor="cloud-extract-cooldown"
                    className="block text-xs font-medium"
                    style={{ color: 'var(--text-primary)' }}
                  >
                    最小请求冷却间隔（1–60 秒）
                  </label>
                  <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                    限制连续发起云端解析与解压的最小时间间隔，降低 115 账号频控风险。
                  </p>
                </div>

                <div className="flex flex-wrap items-center gap-2 shrink-0">
                  <div className="inline-flex items-center gap-1.5">
                    <input
                      id="cloud-extract-cooldown"
                      type="number"
                      min={1}
                      max={60}
                      step={1}
                      value={cooldownInput}
                      onChange={(e) => setCooldownInput(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && cooldownDirty) {
                          e.preventDefault()
                          void handleSaveCooldown()
                        }
                      }}
                      className="prism-input !w-20 h-9 px-2.5 text-base sm:text-xs font-mono text-center tabular-nums"
                    />
                    <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>
                      秒
                    </span>
                  </div>

                  <div className="flex items-center gap-1">
                    {COOLDOWN_PRESETS.map((sec) => {
                      const active = parsedCooldown === sec
                      return (
                        <button
                          key={sec}
                          type="button"
                          disabled={savingCooldown}
                          onClick={() => {
                            setCooldownInput(String(sec))
                            if (config.min_interval_seconds !== sec) {
                              void handleSaveCooldown(sec)
                            }
                          }}
                          className="h-8 px-2 rounded-lg text-xs font-mono tabular-nums cursor-pointer transition-[background-color,color,transform] duration-150 active:scale-[0.97] disabled:opacity-50"
                          style={{
                            backgroundColor: active ? 'var(--accent-soft)' : 'var(--bg-surface)',
                            color: active ? 'var(--accent)' : 'var(--text-secondary)',
                            border: `1px solid ${active ? 'var(--accent-border)' : 'var(--border-control)'}`,
                          }}
                        >
                          {sec}s
                        </button>
                      )
                    })}
                  </div>

                  {cooldownDirty && (
                    <button
                      type="button"
                      disabled={savingCooldown || parsedCooldown === null}
                      onClick={() => void handleSaveCooldown()}
                      className="prism-btn-secondary h-8 px-2.5 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-45"
                    >
                      {savingCooldown && (
                        <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" />
                      )}
                      <span>更新冷却</span>
                    </button>
                  )}
                </div>
              </div>
            </div>
          )}

          {/* Mode B: 3A QR Scan Pane */}
          {acquireMode === 'qr' && (
            <div
              className="rounded-xl p-4 space-y-4"
              style={{
                backgroundColor: 'var(--bg-subtle)',
                border: '1px solid var(--border-subtle)',
              }}
            >
              {/* 5-Slot Inline SegmentedControl (Never <select>) */}
              <div className="space-y-2">
                <span className="block text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                  115 客户端登录槽位
                </span>
                <div className="overflow-x-auto no-scrollbar max-w-full pb-0.5">
                  <SegmentedControl<CloudExtractQrApp>
                    ariaLabel="115 扫码客户端槽位"
                    size="sm"
                    disabled={qrStarting}
                    value={selectedQrApp}
                    onChange={(next) => void handleSelectQrSlot(next)}
                    options={QR_SLOT_SEGMENTS}
                  />
                </div>
              </div>

              {/* Dynamic Info / Risk Warning Callout */}
              <div
                role={activeQrMeta.risk_level === 'high' ? 'alert' : 'note'}
                className="rounded-xl px-3.5 py-2.5 flex items-start gap-2.5 text-xs leading-relaxed"
                style={{
                  backgroundColor: qrNoticeTone.bg,
                  border: `1px solid ${qrNoticeTone.border}`,
                }}
              >
                <QrNoticeIcon className="w-4 h-4 shrink-0 mt-0.5" style={{ color: qrNoticeTone.fg }} />
                <div className="space-y-0.5 min-w-0">
                  <div className="font-semibold" style={{ color: qrNoticeTone.fg }}>
                    {activeQrMeta.label}（SSO 槽位 {activeQrMeta.ssoent}）
                  </div>
                  <p style={{ color: 'var(--text-primary)' }}>
                    {stripLeadingEmoji(activeQrMeta.risk_hint)}
                  </p>
                </div>
              </div>

              {/* Fixed 242x242 QrSafeFrame + Step Guidance */}
              <div className="flex flex-col sm:flex-row items-center sm:items-start gap-5 pt-1">
                {qrStarting || qrSession || qrError ? (
                  <QrSafeFrame
                    size={208}
                    src={qrSession?.qr_data_url}
                    alt={`115 ${activeQrMeta.label} 扫码登录二维码`}
                    state={
                      qrStarting
                        ? 'loading'
                        : qrError || qrSession?.status === 'error' || qrSession?.status === 'expired' || qrSession?.status === 'cancelled'
                        ? 'error'
                        : 'ready'
                    }
                    loadingLabel="正在向 115 申请扫码会话…"
                    errorMessage={getPrivacySafeMessage(
                      '二维码已过期或获取失败，请重新生成',
                      qrError || qrSession?.message,
                      privacyMode,
                    )}
                    onRetry={privacyMode ? undefined : () => void handleStartQr()}
                    retrying={qrStarting}
                    caption={
                      qrSession?.status === 'scanned'
                        ? '已扫码，请在 115 手机 App 中点击确认登录'
                        : qrSession?.status === 'authorized'
                        ? '扫码确认成功，Cookie 已安全落盘'
                        : qrSession?.status === 'waiting'
                        ? `请用 115 App 扫码（槽位：${selectedQrApp}）`
                        : undefined
                    }
                  />
                ) : (
                  <div
                    data-darkreader-ignore=""
                    aria-label="115 扫码二维码占位框"
                    className="rounded-2xl p-4 flex items-center justify-center shrink-0 shadow-sm"
                    style={{
                      width: '242px',
                      height: '242px',
                      backgroundColor: '#ffffff',
                      colorScheme: 'light',
                      isolation: 'isolate',
                      filter: 'none',
                      border: '1px solid #cbd5e1',
                    }}
                  >
                    <div
                      className="w-full h-full rounded-xl flex flex-col items-center justify-center gap-2.5 text-center px-3"
                      style={{
                        border: '2px dashed #cbd5e1',
                        color: '#334155',
                      }}
                    >
                      <QrCode className="w-10 h-10" style={{ color: '#0f172a' }} />
                      <span className="text-xs font-medium leading-relaxed" style={{ color: '#334155' }}>
                        点击右侧按钮生成临时二维码
                      </span>
                    </div>
                  </div>
                )}

                <div className="flex-1 min-w-0 space-y-4 w-full">
                  <div className="space-y-1.5">
                    <div className="text-xs font-semibold" style={{ color: 'var(--text-primary)' }}>
                      扫码获取流程
                    </div>
                    <ol className="list-decimal list-inside space-y-1 text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      <li>优先选择 <code className="font-mono">alipaymini</code> 槽位，避免顶掉浏览器网页端。</li>
                      <li>点击下方「生成扫码二维码」获取临时登录二维码。</li>
                      <li>使用手机 115 App 扫描并确认，系统自动提取并以 <code className="font-mono">0600</code> 落盘。</li>
                    </ol>
                  </div>

                  {/* Live QR Status Pill */}
                  {qrSession && (
                    <div
                      role={qrSession.status === 'error' ? 'alert' : 'status'}
                      className="rounded-xl px-3 py-2 text-xs leading-relaxed flex items-start gap-2"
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
                              backgroundColor: 'var(--info-soft)',
                              border: '1px solid var(--info-border)',
                              color: 'var(--info)',
                            }
                          : {
                              backgroundColor: 'var(--bg-surface)',
                              border: '1px solid var(--border-subtle)',
                              color: 'var(--text-secondary)',
                            }
                      }
                    >
                      {qrSession.status === 'authorized' ? (
                        <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5" />
                      ) : qrSession.status === 'error' || qrSession.status === 'expired' ? (
                        <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                      ) : (
                        <Loader2 data-loading-spinner="true" className="w-4 h-4 shrink-0 mt-0.5 animate-spin" />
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

                  <div className="flex flex-wrap items-center gap-2.5">
                    {!isQrLive ? (
                      <button
                        type="button"
                        disabled={qrStarting || privacyMode}
                        onClick={() => void handleStartQr()}
                        className="prism-btn-primary min-h-[38px] min-w-[144px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                      >
                        {qrStarting ? (
                          <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                        ) : (
                          <QrCode className="w-3.5 h-3.5 shrink-0" />
                        )}
                        <span>{qrStarting ? '生成中…' : '生成扫码二维码'}</span>
                      </button>
                    ) : (
                      <>
                        <button
                          type="button"
                          disabled={qrStarting || privacyMode}
                          onClick={() => void handleStartQr()}
                          className="prism-btn-secondary min-h-[38px] px-3.5 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                        >
                          <RefreshCw className="w-3.5 h-3.5 shrink-0" />
                          <span>重新生成</span>
                        </button>
                        <button
                          type="button"
                          disabled={qrCancelling}
                          onClick={() => void handleCancelQr()}
                          className="min-h-[38px] px-3.5 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 cursor-pointer transition-transform active:scale-[0.97] disabled:opacity-45"
                          style={{
                            backgroundColor: 'var(--danger-soft)',
                            color: 'var(--danger)',
                            border: '1px solid var(--danger-border)',
                          }}
                        >
                          <XCircle className="w-3.5 h-3.5 shrink-0" />
                          <span>{qrCancelling ? '取消中…' : '取消扫码'}</span>
                        </button>
                      </>
                    )}
                    <span className="text-xs" style={{ color: 'var(--text-muted)' }}>
                      会话约 3 分钟有效
                    </span>
                  </div>
                </div>
              </div>
            </div>
          )}

          {/* Action Footer: 1 Solid Primary CTA (manual mode) + Secondary Test + Soft-Danger Clear + Right Verification Pill */}
          <div
            className="pt-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
            style={{ borderTop: '1px solid var(--border-subtle)' }}
          >
            <div className="flex flex-wrap items-center gap-2.5">
              {acquireMode === 'manual' && (
                <button
                  type="button"
                  disabled={savingCookie || testingCookie || privacyMode || (!rawCookie.trim() && !cooldownDirty)}
                  onClick={() => void handleSaveCookie()}
                  className="prism-btn-primary min-h-[38px] min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
                >
                  {savingCookie ? (
                    <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                  ) : (
                    <Save className="w-3.5 h-3.5 shrink-0" />
                  )}
                  <span>{savingCookie ? '校验并保存…' : '保存 Cookie'}</span>
                </button>
              )}

              <button
                type="button"
                disabled={
                  testingCookie ||
                  savingCookie ||
                  (!config.cookie.configured && (acquireMode !== 'manual' || !rawCookie.trim() || privacyMode))
                }
                onClick={() => void handleTestCookie()}
                className="prism-btn-secondary min-h-[38px] min-w-[132px] px-3.5 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-45"
              >
                {testingCookie ? (
                  <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" style={{ color: 'var(--accent)' }} />
                ) : (
                  <ShieldCheck className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                )}
                <span>{testingCookie ? '校验中…' : '测试 Cookie 有效性'}</span>
              </button>

              <button
                type="button"
                disabled={clearingCookie || !config.cookie.configured}
                onClick={() => setConfirmClearOpen(true)}
                className="min-h-[38px] px-3.5 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 cursor-pointer transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed disabled:active:scale-100"
                style={{
                  backgroundColor: 'var(--danger-soft)',
                  color: 'var(--danger)',
                  border: '1px solid var(--danger-border)',
                }}
              >
                <Trash2 className="w-3.5 h-3.5 shrink-0" />
                <span>清除 Cookie</span>
              </button>
            </div>

            {/* Right Verification Status Capsule */}
            <div className="min-w-0 sm:text-right">
              {verifyFeedback ? (
                verifyFeedback.ok ? (
                  <span
                    className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium tabular-nums"
                    style={{
                      backgroundColor: 'var(--success-soft)',
                      color: 'var(--success)',
                      border: '1px solid var(--success-border)',
                    }}
                  >
                    <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                    <span>
                      有效
                      {verifyFeedback.vipLevel ? ` · ${verifyFeedback.vipLevel}` : ''}
                      {verifyFeedback.maskedUid ? ` · ${displayUid(verifyFeedback.maskedUid)}` : ''}
                      {typeof verifyFeedback.latencyMs === 'number' && verifyFeedback.latencyMs > 0
                        ? ` · ${verifyFeedback.latencyMs}ms`
                        : ''}
                    </span>
                  </span>
                ) : (
                  <span
                    role="alert"
                    className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-xl text-xs font-medium"
                    style={{
                      backgroundColor: 'var(--danger-soft)',
                      color: 'var(--danger)',
                      border: '1px solid var(--danger-border)',
                    }}
                  >
                    <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                    <span className="break-words text-left">
                      {getPrivacySafeMessage(
                        'Cookie 校验未通过，请重新测试或更新凭据',
                        verifyFeedback.message,
                        privacyMode,
                      )}
                    </span>
                  </span>
                )
              ) : cookieSummary?.configured ? (
                <span
                  className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-medium tabular-nums"
                  style={
                    cookieSummary.last_verified_ok === false
                      ? {
                          backgroundColor: 'var(--danger-soft)',
                          color: 'var(--danger)',
                          border: '1px solid var(--danger-border)',
                        }
                      : cookieSummary.last_verified_ok === true
                      ? {
                          backgroundColor: 'var(--success-soft)',
                          color: 'var(--success)',
                          border: '1px solid var(--success-border)',
                        }
                      : {
                          backgroundColor: 'var(--bg-subtle)',
                          color: 'var(--text-secondary)',
                          border: '1px solid var(--border-subtle)',
                        }
                  }
                >
                  {cookieSummary.last_verified_ok === false ? (
                    <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
                  ) : (
                    <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                  )}
                  <span>
                    {cookieSummary.last_verified_ok === true
                      ? `上次验证有效${cookieSummary.vip_level ? ` · ${cookieSummary.vip_level}` : ''}${cookieSummary.masked_uid ? ` · ${displayUid(cookieSummary.masked_uid)}` : ''}`
                      : cookieSummary.last_verified_ok === false
                      ? '上次验证未通过，请重新测试或更新'
                      : `已存凭据 · ${displayUid(cookieSummary.masked_uid) || '待校验'}`}
                  </span>
                </span>
              ) : (
                <span className="text-xs" style={{ color: 'var(--text-muted)' }}>
                  尚未配置 Cookie 凭据
                </span>
              )}
            </div>
          </div>
        </LockedControlGuard>
      ) : null}
        </div>
      </CollapsiblePanel>

      {/* Mandatory Structured Confirmation Modal for Clearing Cookie */}
      <DangerConfirmModal
        open={confirmClearOpen}
        title="清除已保存的 115 Cookie 凭据"
        description="将从磁盘删除独立的 Cookie 凭据文件（config/115_cookie.json），清除后云端在线解压将立即停止工作。"
        targetLabel={
          cookieSummary?.masked_uid
            ? `115 Cookie（UID: ${displayUid(cookieSummary.masked_uid)}）`
            : 'config/115_cookie.json'
        }
        consequences={[
          '永久删除本地 0600 权限独立存储的 115 Cookie 凭据',
          '无法使用压缩包在线预览与云端解压，直至重新粘贴或扫码获取',
          '不会影响 115 官方 OpenAPI 离线下载任务与网盘浏览功能',
        ]}
        confirmLabel="确认清除 Cookie"
        loadingLabel="正在清除…"
        tone="danger"
        loading={clearingCookie}
        onConfirm={handleConfirmClearCookie}
        onCancel={() => setConfirmClearOpen(false)}
      />
    </>
  )
}
