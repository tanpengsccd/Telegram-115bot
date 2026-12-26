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
  Info,
} from 'lucide-react'
import { motion } from 'motion/react'
import { api, type QrSession, type ThemeMode } from '@shared/api/client'
import { QrSafeFrame } from '@shared/components/QrSafeFrame'
import { TagChipInput } from '@shared/components/TagChipInput'
import { EmeraldBrandMark } from '../components/EmeraldBrandMark'
import { EmeraldSwitch } from '../components/EmeraldSwitch'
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

  const [username, setUsername] = useState('admin')
  const [password, setPassword] = useState('')
  const [confirmPwd, setConfirmPwd] = useState('')
  const [showPwd, setShowPwd] = useState(false)

  const [appId115, setAppId115] = useState('')
  const [qrRequested, setQrRequested] = useState(false)
  const [qrSession, setQrSession] = useState<QrSession | null>(null)
  const [qrLoading, setQrLoading] = useState(false)
  const [qrError, setQrError] = useState<string | null>(null)
  const pollTimerRef = useRef<number | null>(null)
  const pollGenRef = useRef(0)

  const [tgEnabled, setTgEnabled] = useState(true)
  const [botToken, setBotToken] = useState('')
  const [allowedUserIds, setAllowedUserIds] = useState<string[]>([])
  const [defaultPath, setDefaultPath] = useState('/115BotDownload')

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

  const schedulePoll = (sessionId: string, gen: number) => {
    pollTimerRef.current = window.setTimeout(async () => {
      if (gen !== pollGenRef.current) return
      try {
        const st = await api.setupQrStatus(sessionId)
        if (gen !== pollGenRef.current) return
        setQrSession(st)
        if (st.status === 'authorized' || st.status === 'expired' || st.status === 'error') {
          stopPoll()
          return
        }
        schedulePoll(sessionId, gen)
      } catch (err: any) {
        if (gen !== pollGenRef.current) return
        stopPoll()
        setQrError(err?.message || '轮询扫码状态失败，请重新生成二维码')
      }
    }, 2000)
  }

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
    stopPoll()
    const gen = pollGenRef.current
    setQrRequested(true)
    setQrLoading(true)
    setQrError(null)
    setQrSession(null)
    try {
      const res = await api.setupQrStart(appId115.trim())
      if (gen !== pollGenRef.current) return
      setQrSession(res)
      schedulePoll(res.session_id, gen)
    } catch (err: any) {
      if (gen !== pollGenRef.current) return
      const msg = err?.message || '生成二维码失败，请核对 AppID 与网络连接'
      setQrError(msg)
      setError(msg)
    } finally {
      if (gen === pollGenRef.current) {
        setQrLoading(false)
      }
    }
  }

  const finishSetup = async () => {
    if (submitting) return
    setError('')
    setSubmitting(true)
    try {
      const res = await api.setupComplete({
        username: username.trim(),
        password,
        app_id_115: appId115.trim(),
        tg_enabled: tgEnabled && Boolean(botToken.trim()),
        bot_token: botToken.trim(),
        allowed_users: allowedUserIds.join(', '),
        default_save_path: defaultPath.trim(),
      })
      stopPoll()
      onComplete(res.username)
    } catch (err: any) {
      setError(err?.message || '初始化保存失败')
    } finally {
      setSubmitting(false)
    }
  }

  const qrFrameState: 'loading' | 'ready' | 'error' = qrLoading
    ? 'loading'
    : qrError || qrSession?.status === 'expired' || qrSession?.status === 'error'
    ? 'error'
    : qrSession?.qr_data_url
    ? 'ready'
    : 'loading'

  return (
    <div className="min-h-screen em-canvas flex items-center justify-center px-4 py-10 relative">
      <div className="fixed top-4 right-4 z-20">
        <ColorModeToggle mode={colorMode} onChange={onColorModeChange} />
      </div>

      <motion.div
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        transition={{ duration: 0.18, ease: [0.23, 1, 0.32, 1] }}
        className="w-full max-w-[540px]"
      >
        <div className="em-panel rounded-2xl !p-6 sm:!p-7 space-y-6">
          <div className="flex items-center gap-3.5">
            <EmeraldBrandMark size={42} />
            <div>
              <h1 className="text-lg font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
                初始化 Telegram-115Bot
              </h1>
              <p className="text-xs mt-0.5 leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                完成 3 步引导后将自动原子写入 <code>config/config.yaml</code>
              </p>
            </div>
          </div>

          {/* Flat Precision Stepper */}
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
                      ? 'var(--accent-ink)'
                      : done
                      ? 'var(--success)'
                      : 'var(--text-muted)',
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

          {step === 1 && (
            <div className="space-y-4">
              <div className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                <Shield className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                设置管理员账号与密码
              </div>
              <div className="space-y-1.5">
                <label htmlFor="em-setup-user" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                  管理员用户名
                </label>
                <input
                  id="em-setup-user"
                  type="text"
                  autoComplete="username"
                  value={username}
                  onChange={(e) => {
                    setUsername(e.target.value)
                    if (error) setError('')
                  }}
                  placeholder="admin"
                  className="em-input h-10 px-3 text-base sm:text-sm"
                />
              </div>
              <div className="space-y-1.5">
                <label htmlFor="em-setup-pwd" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                  管理员密码（至少 6 位）
                </label>
                <div className="relative">
                  <input
                    id="em-setup-pwd"
                    type={showPwd ? 'text' : 'password'}
                    autoComplete="new-password"
                    value={password}
                    onChange={(e) => {
                      setPassword(e.target.value)
                      if (error) setError('')
                    }}
                    placeholder="请设置工作台登录密码"
                    className="em-input h-10 pl-3 pr-10 text-base sm:text-sm"
                  />
                  <button
                    type="button"
                    onClick={() => setShowPwd((v) => !v)}
                    aria-label={showPwd ? '隐藏密码' : '显示密码'}
                    className="em-btn-ghost absolute right-1 top-1/2 -translate-y-1/2 w-8 h-8 rounded-lg inline-flex items-center justify-center"
                  >
                    {showPwd ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                  </button>
                </div>
              </div>
              <div className="space-y-1.5">
                <label htmlFor="em-setup-confirm" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                  确认密码
                </label>
                <input
                  id="em-setup-confirm"
                  type={showPwd ? 'text' : 'password'}
                  autoComplete="new-password"
                  value={confirmPwd}
                  onChange={(e) => {
                    setConfirmPwd(e.target.value)
                    if (error) setError('')
                  }}
                  placeholder="再次输入登录密码"
                  className="em-input h-10 px-3 text-base sm:text-sm"
                />
              </div>
            </div>
          )}

          {step === 2 && (
            <div className="space-y-4">
              <div className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                <QrCode className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                绑定 115 开放平台（可选，可稍后在总览授权）
              </div>
              <div className="space-y-1.5">
                <label htmlFor="em-setup-appid" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                  115 开放平台 AppID
                </label>
                <div className="flex gap-2">
                  <input
                    id="em-setup-appid"
                    type="text"
                    value={appId115}
                    onChange={(e) => {
                      setAppId115(e.target.value)
                      if (error) setError('')
                    }}
                    placeholder="例如：100195123"
                    className="em-input h-10 px-3 text-base sm:text-sm font-mono flex-1"
                  />
                  <button
                    type="button"
                    onClick={() => void startQr()}
                    disabled={qrLoading}
                    className="em-btn-secondary h-10 min-w-[114px] px-4 rounded-xl text-xs shrink-0 inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
                  >
                    {qrLoading && (
                      <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
                    )}
                    <span>{qrLoading ? '生成中…' : '生成二维码'}</span>
                  </button>
                </div>
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  登录 <code className="font-mono">open.115.com</code> 开放平台创建应用即可获取数字 AppID；若暂时手头没有，可直接点击下方「跳过并继续」，稍后在「系统设置 → 核心凭证」补填。
                </p>
              </div>

              {qrRequested && (
                <div
                  className="rounded-xl p-5 flex flex-col items-center gap-3"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-subtle)',
                  }}
                >
                  <QrSafeFrame
                    src={qrSession?.qr_data_url}
                    size={208}
                    state={qrFrameState}
                    loadingLabel="正在生成 115 登录二维码…"
                    errorMessage={qrError || qrSession?.message || '二维码已过期或获取失败'}
                    onRetry={() => void startQr()}
                    retrying={qrLoading}
                    caption="使用手机 115 App 扫一扫确认授权"
                  />
                  {qrSession?.message && (
                    <div
                      className="text-xs font-medium px-3 py-1 rounded-full inline-flex items-center gap-1.5"
                      style={{
                        backgroundColor:
                          qrSession.status === 'authorized'
                            ? 'var(--success-soft)'
                            : qrFrameState === 'error'
                            ? 'var(--danger-soft)'
                            : 'var(--bg-surface)',
                        color:
                          qrSession.status === 'authorized'
                            ? 'var(--success)'
                            : qrFrameState === 'error'
                            ? 'var(--danger)'
                            : 'var(--text-secondary)',
                        border: `1px solid ${
                          qrSession.status === 'authorized'
                            ? 'var(--success-border)'
                            : qrFrameState === 'error'
                            ? 'var(--danger-border)'
                            : 'var(--border-strong)'
                        }`,
                      }}
                    >
                      {qrSession.status === 'authorized' && <CheckCircle2 className="w-3.5 h-3.5" />}
                      {qrSession.message}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {step === 3 && (
            <div className="space-y-4">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                  <Send className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
                  Telegram Bot 与默认目录（可选）
                </div>
                <div className="flex items-center gap-2">
                  <span className="text-xs" style={{ color: 'var(--text-secondary)' }}>启用 TG Bot</span>
                  <EmeraldSwitch checked={tgEnabled} onChange={setTgEnabled} ariaLabel="启用 Telegram Bot" />
                </div>
              </div>

              {tgEnabled && (
                <div
                  className="space-y-3.5 pt-3"
                  style={{ borderTop: '1px solid var(--border-subtle)' }}
                >
                  <div className="space-y-1.5">
                    <label htmlFor="em-setup-bot-token" className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      Bot Token（留空则纯 Web 模式运行）
                    </label>
                    <input
                      id="em-setup-bot-token"
                      type="text"
                      value={botToken}
                      onChange={(e) => {
                        setBotToken(e.target.value)
                        if (error) setError('')
                      }}
                      placeholder="123456:ABC-DEF..."
                      className="em-input h-10 px-3 text-base sm:text-sm font-mono"
                    />
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      在 Telegram 中搜索官方机器人 <code className="font-mono">@BotFather</code>，发送 <code className="font-mono">/newbot</code> 按提示创建即可获得 Token。
                    </p>
                  </div>

                  {!botToken.trim() && (
                    <div
                      role="status"
                      className="rounded-xl px-3.5 py-2.5 flex items-start gap-2 text-xs leading-relaxed"
                      style={{
                        backgroundColor: 'var(--warning-soft)',
                        border: '1px solid var(--warning-border)',
                        color: 'var(--warning)',
                      }}
                    >
                      <Info className="w-4 h-4 shrink-0 mt-0.5" />
                      <span>
                        已开启 TG Bot 但尚未填写 Bot Token：点击完成后系统将先以<strong>纯 Web 控制台模式</strong>启动，后续随时可在「系统设置 → 核心凭证」补填 Token 并热重启。
                      </span>
                    </div>
                  )}

                  <div className="space-y-1.5">
                    <label className="block text-xs font-medium" style={{ color: 'var(--text-secondary)' }}>
                      允许使用的 TG 用户 ID（按回车、逗号或空格分隔）
                    </label>
                    <TagChipInput
                      values={allowedUserIds}
                      onChange={setAllowedUserIds}
                      ariaLabel="允许的 TG 用户 ID"
                      placeholder="例如：123456789"
                      validate={(tok) => (/^-?\d+$/.test(tok) ? null : '须为数字 ID')}
                    />
                    <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                      向 Telegram 的 <code className="font-mono">@userinfobot</code> 发送任意消息即可查看您的纯数字 User ID，仅白名单内的账号可操控机器人。
                    </p>
                  </div>
                </div>
              )}

              <div className="space-y-1.5 pt-2" style={{ borderTop: '1px solid var(--border-subtle)' }}>
                <label
                  htmlFor="em-setup-default-path"
                  className="flex items-center gap-1.5 text-xs font-medium"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  <Folder className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                  初始 115 默认下载目录
                </label>
                <input
                  id="em-setup-default-path"
                  type="text"
                  value={defaultPath}
                  onChange={(e) => setDefaultPath(e.target.value)}
                  placeholder="/115BotDownload"
                  className="em-input h-10 px-3 text-base sm:text-sm font-mono"
                />
              </div>
            </div>
          )}

          {error && (
            <div
              role="alert"
              className="rounded-xl px-3.5 py-2.5 text-xs font-medium"
              style={{
                backgroundColor: 'var(--danger-soft)',
                border: '1px solid var(--danger-border)',
                color: 'var(--danger)',
              }}
            >
              {error}
            </div>
          )}

          <div className="flex items-center justify-between gap-3 pt-2" style={{ borderTop: '1px solid var(--border-subtle)' }}>
            {step > 1 ? (
              <button
                type="button"
                onClick={() => {
                  setError('')
                  setStep((step - 1) as 1 | 2)
                }}
                className="em-btn-secondary h-10 min-w-[104px] px-4 rounded-xl text-xs sm:text-sm inline-flex items-center justify-center gap-1.5"
              >
                <ArrowLeft className="w-4 h-4 shrink-0" />
                <span>上一步</span>
              </button>
            ) : (
              <div />
            )}

            {step === 1 && (
              <button
                type="button"
                onClick={nextFromStep1}
                className="em-btn-primary h-10 min-w-[120px] px-6 rounded-xl text-sm inline-flex items-center justify-center gap-1.5"
              >
                <span>下一步</span>
                <ArrowRight className="w-4 h-4 shrink-0" />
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
                className="em-btn-primary h-10 min-w-[136px] px-6 rounded-xl text-sm inline-flex items-center justify-center gap-1.5"
              >
                <span>{qrSession?.status === 'authorized' ? '下一步' : '跳过并继续'}</span>
                <ArrowRight className="w-4 h-4 shrink-0" />
              </button>
            )}

            {step === 3 && (
              <button
                type="button"
                onClick={() => void finishSetup()}
                disabled={submitting}
                className="em-btn-primary h-10 min-w-[196px] px-6 rounded-xl text-sm inline-flex items-center justify-center gap-2 disabled:opacity-60"
              >
                {submitting ? (
                  <>
                    <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin shrink-0" />
                    <span>初始化中…</span>
                  </>
                ) : (
                  <span>完成初始化并进入工作台</span>
                )}
              </button>
            )}
          </div>
        </div>
      </motion.div>
    </div>
  )
}
