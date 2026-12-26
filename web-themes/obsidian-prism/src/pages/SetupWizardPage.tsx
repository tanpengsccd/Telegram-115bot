import React, { useEffect, useRef, useState } from 'react'
import {
  Shield,
  QrCode,
  Send,
  CheckCircle2,
  ArrowRight,
  ArrowLeft,
  Loader2,
  Folder,
  Eye,
  EyeOff,
  AlertTriangle,
} from 'lucide-react'
import { motion } from 'motion/react'
import { api, type QrSession, type ThemeMode } from '@shared/api/client'
import { QrSafeFrame } from '@shared/components/QrSafeFrame'
import { TagChipInput } from '@shared/components/TagChipInput'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { PrismBrandMark } from '../components/PrismBrandMark'
import { PrismSwitch } from '../components/PrismSwitch'
import { ColorModeToggle } from '../components/ColorModeToggle'

interface Props {
  onComplete: (username: string) => void
  colorMode: ThemeMode
  onColorModeChange: (next: ThemeMode) => void
}

const STEPS = [
  { n: 1 as const, label: '管理员账号' },
  { n: 2 as const, label: '115 扫码' },
  { n: 3 as const, label: 'TG 与目录' },
]

export default function SetupWizardPage({ onComplete, colorMode, onColorModeChange }: Props) {
  const [step, setStep] = useState<1 | 2 | 3>(1)

  // Step 1
  const [username, setUsername] = useState('admin')
  const [password, setPassword] = useState('')
  const [confirmPwd, setConfirmPwd] = useState('')
  const [showPwd, setShowPwd] = useState(false)

  // Step 2: recursive setTimeout + pollGenRef guard
  const [appId115, setAppId115] = useState('')
  const [qrStarted, setQrStarted] = useState(false)
  const [qrSession, setQrSession] = useState<QrSession | null>(null)
  const [qrLoading, setQrLoading] = useState(false)
  const [qrError, setQrError] = useState<string | null>(null)
  const pollTimerRef = useRef<number | null>(null)
  const pollGenRef = useRef(0)

  // Step 3
  const [tgEnabled, setTgEnabled] = useState(true)
  const [botToken, setBotToken] = useState('')
  const [allowedUserIds, setAllowedUserIds] = useState<string[]>([])
  const [defaultPath, setDefaultPath] = useState('/115BotDownload')
  const [confirmWebOnlyOpen, setConfirmWebOnlyOpen] = useState(false)

  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  const stopPoll = () => {
    pollGenRef.current += 1
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
  }

  useEffect(() => {
    return () => stopPoll()
  }, [])

  const nextFromStep1 = () => {
    setError('')
    if (!username.trim()) {
      setError('请输入管理员用户名')
      return
    }
    if (password.length < 6) {
      setError('管理员密码长度至少为 6 位')
      return
    }
    if (password !== confirmPwd) {
      setError('两次输入的密码不一致')
      return
    }
    setStep(2)
  }

  const startQr = async () => {
    if (qrLoading) return
    if (!appId115.trim()) {
      setError('请先填写 115 开放平台 AppID')
      return
    }
    setError('')
    setQrError(null)
    stopPoll()
    const gen = pollGenRef.current
    setQrStarted(true)
    setQrLoading(true)
    setQrSession(null)

    try {
      const res = await api.setupQrStart(appId115.trim())
      if (gen !== pollGenRef.current) return
      setQrSession(res)
      setQrLoading(false)

      const pollOnce = async () => {
        if (gen !== pollGenRef.current) return
        try {
          const st = await api.setupQrStatus(res.session_id)
          if (gen !== pollGenRef.current) return
          setQrSession(st)
          if (st.status === 'authorized') {
            stopPoll()
            return
          }
          if (st.status === 'expired' || st.status === 'error' || st.status === 'cancelled') {
            stopPoll()
            setQrError(st.message || '二维码已过期，请点击重新生成')
            return
          }
          pollTimerRef.current = window.setTimeout(() => {
            void pollOnce()
          }, 2000)
        } catch (err: any) {
          if (gen !== pollGenRef.current) return
          stopPoll()
          setQrError(err?.message || '查询扫码状态失败，请重新生成二维码')
        }
      }

      pollTimerRef.current = window.setTimeout(() => {
        void pollOnce()
      }, 2000)
    } catch (err: any) {
      if (gen !== pollGenRef.current) return
      const msg = err?.message || '生成二维码失败'
      setQrError(msg)
      setError(msg)
      setQrLoading(false)
    }
  }

  const executeSetupComplete = async (enableTg: boolean) => {
    if (submitting) return
    setError('')
    setSubmitting(true)
    try {
      const res = await api.setupComplete({
        username: username.trim(),
        password,
        app_id_115: appId115.trim(),
        tg_enabled: enableTg,
        bot_token: enableTg ? botToken.trim() : '',
        allowed_users: enableTg ? allowedUserIds.join(', ') : '',
        default_save_path: defaultPath.trim(),
      })
      stopPoll()
      setConfirmWebOnlyOpen(false)
      onComplete(res.username)
    } catch (err: any) {
      setError(err?.message || '初始化保存失败')
    } finally {
      setSubmitting(false)
    }
  }

  const handleFinishClick = () => {
    if (submitting) return
    // Never silently disable TG Bot when user left tgEnabled=true without a token
    if (tgEnabled && !botToken.trim()) {
      setConfirmWebOnlyOpen(true)
      return
    }
    void executeSetupComplete(tgEnabled)
  }

  const qrFrameState: 'loading' | 'ready' | 'error' = qrLoading
    ? 'loading'
    : qrError || qrSession?.status === 'expired' || qrSession?.status === 'error'
    ? 'error'
    : qrSession?.qr_data_url
    ? 'ready'
    : 'loading'

  return (
    <div className="min-h-screen prism-canvas flex items-center justify-center px-4 py-10 relative">
      <div className="fixed top-4 right-4 z-20">
        <ColorModeToggle mode={colorMode} onChange={onColorModeChange} />
      </div>

      <motion.div
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        transition={{ duration: 0.22, ease: [0.23, 1, 0.32, 1] }}
        className="w-full max-w-[540px]"
      >
        <div
          className="rounded-3xl p-1.5"
          style={{
            backgroundColor: 'var(--bg-subtle)',
            border: '1px solid var(--border-subtle)',
          }}
        >
          <div className="prism-card prism-card-accent rounded-[20px] !p-6 sm:!p-7 space-y-6">
            <div className="flex flex-col items-center text-center gap-2.5">
              <PrismBrandMark size={44} />
              <div>
                <h1 className="text-xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
                  初始化 Telegram-115Bot
                </h1>
                <p className="text-xs mt-1 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  3 步完成核心引导，配置将自动原子落盘至 <code>config/config.yaml</code>
                </p>
              </div>
            </div>

            {/* Stepper */}
            <div className="grid grid-cols-3 gap-2">
              {STEPS.map((s) => {
                const active = step === s.n
                const done = step > s.n
                return (
                  <div
                    key={s.n}
                    className="py-2 px-2.5 rounded-xl text-center text-xs font-medium flex items-center justify-center gap-1.5"
                    style={{
                      backgroundColor: active
                        ? 'var(--accent-soft)'
                        : done
                        ? 'var(--success-soft)'
                        : 'var(--bg-subtle)',
                      color: active
                        ? 'var(--accent)'
                        : done
                        ? 'var(--success)'
                        : 'var(--text-secondary)',
                      border: `1px solid ${
                        active
                          ? 'var(--accent-border)'
                          : done
                          ? 'var(--success-border)'
                          : 'var(--border-subtle)'
                      }`,
                    }}
                  >
                    {done ? (
                      <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                    ) : (
                      <span className="font-mono tabular-nums">{s.n}.</span>
                    )}
                    <span className="truncate">{s.label}</span>
                  </div>
                )
              })}
            </div>

            {/* Step 1 */}
            {step === 1 && (
              <div className="space-y-4">
                <div className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                  <Shield className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                  设置管理员账号与密码
                </div>
                <div className="space-y-1.5">
                  <label htmlFor="setup-user" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                    管理员用户名
                  </label>
                  <input
                    id="setup-user"
                    type="text"
                    value={username}
                    onChange={(e) => {
                      setUsername(e.target.value)
                      if (error) setError('')
                    }}
                    placeholder="admin"
                    className="prism-input h-10 px-3.5 text-base sm:text-sm"
                  />
                </div>
                <div className="space-y-1.5">
                  <label htmlFor="setup-pwd" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                    管理员密码（至少 6 位）
                  </label>
                  <div className="relative">
                    <input
                      id="setup-pwd"
                      type={showPwd ? 'text' : 'password'}
                      value={password}
                      onChange={(e) => {
                        setPassword(e.target.value)
                        if (error) setError('')
                      }}
                      placeholder="请设置控制台登录密码"
                      className="prism-input h-10 pl-3.5 pr-11 text-base sm:text-sm"
                    />
                    <button
                      type="button"
                      data-touch-target="true"
                      onClick={() => setShowPwd((v) => !v)}
                      aria-label={showPwd ? '隐藏密码' : '显示密码'}
                      className="absolute right-1.5 top-1/2 -translate-y-1/2 w-8 h-8 rounded-lg inline-flex items-center justify-center cursor-pointer"
                      style={{ color: 'var(--text-secondary)' }}
                    >
                      {showPwd ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                    </button>
                  </div>
                </div>
                <div className="space-y-1.5">
                  <label htmlFor="setup-confirm" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                    确认密码
                  </label>
                  <input
                    id="setup-confirm"
                    type={showPwd ? 'text' : 'password'}
                    value={confirmPwd}
                    onChange={(e) => {
                      setConfirmPwd(e.target.value)
                      if (error) setError('')
                    }}
                    placeholder="再次输入登录密码"
                    className="prism-input h-10 px-3.5 text-base sm:text-sm"
                  />
                </div>
              </div>
            )}

            {/* Step 2 */}
            {step === 2 && (
              <div className="space-y-4">
                <div className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                  <QrCode className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                  绑定 115 开放平台（可选，可稍后在控制台配置）
                </div>
                <div className="space-y-1.5">
                  <label htmlFor="setup-appid" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                    115 开放平台 AppID
                  </label>
                  <div className="flex gap-2">
                    <input
                      id="setup-appid"
                      type="text"
                      value={appId115}
                      onChange={(e) => {
                        setAppId115(e.target.value)
                        if (error) setError('')
                      }}
                      placeholder="例如：100195123"
                      className="prism-input h-10 px-3.5 text-base sm:text-sm font-mono flex-1"
                    />
                    <button
                      type="button"
                      onClick={() => void startQr()}
                      disabled={qrLoading}
                      className="prism-btn-secondary h-10 min-w-[108px] px-4 rounded-xl text-xs shrink-0 inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
                    >
                      {qrLoading && <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />}
                      <span>{qrLoading ? '生成中…' : '生成二维码'}</span>
                    </button>
                  </div>
                  <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                    获取指引：登录 115 开放平台（<code>open.115.com</code>）→ 创建个人应用 → 复制纯数字 <strong>AppID</strong> 填入上方，再点「生成二维码」用手机 115 App 扫一扫完成授权。
                  </p>
                </div>

                {qrStarted && (
                  <div
                    className="rounded-2xl p-5 flex flex-col items-center gap-3"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      border: '1px solid var(--border-subtle)',
                    }}
                  >
                    <QrSafeFrame
                      state={qrFrameState}
                      src={qrSession?.qr_data_url}
                      size={192}
                      caption="使用手机 115 App 扫一扫授权"
                      loadingLabel="正在向 115 请求扫码会话…"
                      errorMessage={qrError || qrSession?.message || '二维码已失效，请重新生成'}
                      onRetry={() => void startQr()}
                      retrying={qrLoading}
                    />
                    <div
                      className="text-xs font-medium px-3 py-1.5 rounded-full inline-flex items-center gap-1.5 text-center"
                      style={{
                        backgroundColor:
                          qrSession?.status === 'authorized'
                            ? 'var(--success-soft)'
                            : qrFrameState === 'error'
                            ? 'var(--danger-soft)'
                            : 'var(--bg-elevated)',
                        color:
                          qrSession?.status === 'authorized'
                            ? 'var(--success)'
                            : qrFrameState === 'error'
                            ? 'var(--danger)'
                            : 'var(--text-secondary)',
                        border: `1px solid ${
                          qrSession?.status === 'authorized'
                            ? 'var(--success-border)'
                            : qrFrameState === 'error'
                            ? 'var(--danger-border)'
                            : 'var(--border-subtle)'
                        }`,
                      }}
                    >
                      {qrSession?.status === 'authorized' && <CheckCircle2 className="w-3.5 h-3.5" />}
                      <span>{qrError || qrSession?.message || '正在生成二维码…'}</span>
                    </div>
                  </div>
                )}
              </div>
            )}

            {/* Step 3 */}
            {step === 3 && (
              <div className="space-y-4">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                    <Send className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                    Telegram Bot 与默认目录（可选）
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>启用 TG Bot</span>
                    <PrismSwitch
                      checked={tgEnabled}
                      onChange={setTgEnabled}
                      ariaLabel="启用 Telegram Bot"
                    />
                  </div>
                </div>

                {tgEnabled ? (
                  <div
                    className="space-y-3.5 rounded-2xl p-4"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      border: '1px solid var(--border-subtle)',
                    }}
                  >
                    <div className="space-y-1.5">
                      <label htmlFor="setup-bot-token" className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                        Bot Token
                      </label>
                      <input
                        id="setup-bot-token"
                        type="text"
                        value={botToken}
                        onChange={(e) => {
                          setBotToken(e.target.value)
                          if (error) setError('')
                        }}
                        placeholder="123456:ABC-DEF..."
                        className="prism-input h-10 px-3 text-base sm:text-sm font-mono"
                      />
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        在 Telegram 搜索 <code>@BotFather</code> 发送 <code>/newbot</code> 即可获得 Bot Token；若暂不使用机器人，请关闭上方「启用 TG Bot」开关。
                      </p>
                    </div>
                    <div className="space-y-1.5">
                      <label className="block text-xs font-medium" style={{ color: 'var(--text-primary)' }}>
                        允许使用的 TG 用户 ID（按回车或逗号分隔）
                      </label>
                      <TagChipInput
                        values={allowedUserIds}
                        onChange={setAllowedUserIds}
                        ariaLabel="允许的 TG 用户 ID"
                        placeholder="例如：123456789"
                        validate={(tok) => (/^-?\d+$/.test(tok) ? null : '需为数字 ID')}
                      />
                      <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                        在 Telegram 向 <code>@userinfobot</code> 发送任意消息即可查看您的纯数字 User ID，用于白名单鉴权。
                      </p>
                    </div>
                    {!botToken.trim() && (
                      <div
                        className="rounded-xl px-3 py-2 text-xs leading-relaxed flex items-start gap-2"
                        style={{
                          backgroundColor: 'var(--warning-soft)',
                          border: '1px solid var(--warning-border)',
                          color: 'var(--warning)',
                        }}
                      >
                        <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                        <span style={{ color: 'var(--text-primary)' }}>
                          当前已开启「启用 TG Bot」但尚未填写 Bot Token；如直接点击完成，系统会询问您是否切换为纯 Web 模式运行。
                        </span>
                      </div>
                    )}
                  </div>
                ) : (
                  <div
                    className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed"
                    style={{
                      backgroundColor: 'var(--bg-subtle)',
                      border: '1px solid var(--border-subtle)',
                      color: 'var(--text-secondary)',
                    }}
                  >
                    将以<strong>纯 Web 面板模式</strong>启动服务，后续随时可在「系统设置 → 核心凭证」中补充 Bot Token 并热启用。
                  </div>
                )}

                <div className="space-y-1.5">
                  <label
                    htmlFor="setup-default-path"
                    className="flex items-center gap-1.5 text-xs font-medium"
                    style={{ color: 'var(--text-primary)' }}
                  >
                    <Folder className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                    初始 115 默认下载目录
                  </label>
                  <input
                    id="setup-default-path"
                    type="text"
                    value={defaultPath}
                    onChange={(e) => setDefaultPath(e.target.value)}
                    placeholder="/115BotDownload"
                    className="prism-input h-10 px-3.5 text-base sm:text-sm font-mono"
                  />
                </div>
              </div>
            )}

            {error && (
              <div
                role="alert"
                className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed"
                style={{
                  backgroundColor: 'var(--danger-soft)',
                  border: '1px solid var(--danger-border)',
                  color: 'var(--danger)',
                }}
              >
                {error}
              </div>
            )}

            {/* Footer Controls */}
            <div className="flex items-center justify-between gap-3 pt-2">
              {step > 1 ? (
                <button
                  type="button"
                  disabled={submitting}
                  onClick={() => {
                    setError('')
                    if (step === 2) stopPoll()
                    setStep((step - 1) as 1 | 2)
                  }}
                  className="prism-btn-secondary h-10 px-4 rounded-xl text-xs sm:text-sm inline-flex items-center gap-1.5 disabled:opacity-50"
                >
                  <ArrowLeft className="w-4 h-4" />
                  上一步
                </button>
              ) : (
                <div />
              )}

              {step === 1 && (
                <button
                  type="button"
                  onClick={nextFromStep1}
                  className="prism-btn-primary h-11 min-w-[128px] px-6 rounded-xl text-sm inline-flex items-center justify-center gap-1.5"
                >
                  <span>下一步</span>
                  <ArrowRight className="w-4 h-4" />
                </button>
              )}

              {step === 2 && (
                <button
                  type="button"
                  onClick={() => {
                    setError('')
                    stopPoll()
                    setStep(3)
                  }}
                  className="prism-btn-primary h-11 min-w-[144px] px-6 rounded-xl text-sm inline-flex items-center justify-center gap-1.5"
                >
                  <span>{qrSession?.status === 'authorized' ? '下一步' : '跳过并继续'}</span>
                  <ArrowRight className="w-4 h-4" />
                </button>
              )}

              {step === 3 && (
                <button
                  type="button"
                  onClick={handleFinishClick}
                  disabled={submitting}
                  className="prism-btn-primary h-11 min-w-[216px] px-6 rounded-xl text-sm inline-flex items-center justify-center gap-2 disabled:opacity-60"
                >
                  {submitting ? (
                    <>
                      <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin shrink-0" />
                      <span>正在初始化…</span>
                    </>
                  ) : (
                    <span>完成初始化并进入控制台</span>
                  )}
                </button>
              )}
            </div>
          </div>
        </div>
      </motion.div>

      <DangerConfirmModal
        open={confirmWebOnlyOpen}
        title="未填写 Telegram Bot Token"
        description="您当前开启了「启用 TG Bot」，但尚未填写 Bot Token。Telegram 机器人需要有效 Token 才能启动。您可以返回填写，或明确确认暂以纯 Web 面板模式完成初始化（关闭 TG Bot）。"
        confirmLabel="以纯 Web 模式继续"
        loadingLabel="正在初始化…"
        cancelLabel="返回填写 Token"
        tone="warning"
        loading={submitting}
        onConfirm={() => void executeSetupComplete(false)}
        onCancel={() => setConfirmWebOnlyOpen(false)}
      />
    </div>
  )
}
