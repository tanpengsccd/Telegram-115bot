import React, { useEffect, useRef, useState } from 'react'
import {
  CloudDownload,
  Shield,
  QrCode,
  Send,
  CheckCircle2,
  ArrowRight,
  ArrowLeft,
  Loader2,
  Folder,
} from 'lucide-react'
import { api } from '../api/client'

interface Props {
  onComplete: (username: string) => void
}

export default function SetupWizardPage({ onComplete }: Props) {
  const [step, setStep] = useState<1 | 2 | 3>(1)

  // Step 1: Admin account
  const [username, setUsername] = useState('admin')
  const [password, setPassword] = useState('')
  const [confirmPwd, setConfirmPwd] = useState('')

  // Step 2: 115 AppID + QR
  const [appId115, setAppId115] = useState('')
  const [qrSession, setQrSession] = useState<any>(null)
  const [qrLoading, setQrLoading] = useState(false)
  const pollRef = useRef<number | null>(null)

  // Step 3: Optional TG Bot & default folder
  const [tgEnabled, setTgEnabled] = useState(true)
  const [botToken, setBotToken] = useState('')
  const [allowedUsers, setAllowedUsers] = useState('')
  const [defaultPath, setDefaultPath] = useState('/115BotDownload')

  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  const stopPoll = () => {
    if (pollRef.current) {
      window.clearInterval(pollRef.current)
      pollRef.current = null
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
    if (!appId115.trim()) {
      setError('请先填写 115 开放平台 AppID')
      return
    }
    setError('')
    stopPoll()
    setQrLoading(true)
    setQrSession(null)
    try {
      const res = await api.setupQrStart(appId115.trim())
      setQrSession(res)
      pollRef.current = window.setInterval(async () => {
        try {
          const st = await api.setupQrStatus(res.session_id)
          setQrSession(st)
          if (st.status === 'authorized' || st.status === 'expired' || st.status === 'error') {
            stopPoll()
          }
        } catch {
          stopPoll()
        }
      }, 2000)
    } catch (err: any) {
      setError(err?.message || '生成二维码失败')
    } finally {
      setQrLoading(false)
    }
  }

  const finishSetup = async () => {
    setError('')
    setSubmitting(true)
    try {
      const res = await api.setupComplete({
        username: username.trim(),
        password,
        app_id_115: appId115.trim(),
        tg_enabled: tgEnabled && Boolean(botToken.trim()),
        bot_token: botToken.trim(),
        allowed_users: allowedUsers.trim(),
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

  return (
    <div className="min-h-screen bg-gradient-to-br from-slate-100 via-indigo-50/50 to-sky-50 flex items-center justify-center px-4 py-8">
      <div className="w-full max-w-lg bg-white rounded-3xl shadow-xl border border-slate-200/80 p-6 sm:p-8 space-y-6">
        <div className="flex flex-col items-center text-center">
          <div className="w-14 h-14 rounded-2xl bg-gradient-to-br from-indigo-600 to-sky-500 flex items-center justify-center text-white shadow-md mb-3">
            <CloudDownload className="w-7 h-7" />
          </div>
          <h1 className="text-xl font-bold text-slate-900">欢迎使用 Telegram-115Bot</h1>
          <p className="text-xs text-slate-500 mt-1">
            无需手写 config.yaml，3 步完成初始化（所有设置将自动原子落盘至 config/config.yaml）
          </p>
        </div>

        {/* 步骤条 */}
        <div className="grid grid-cols-3 gap-2 text-xs">
          {[
            { n: 1, label: '1. 管理员账号' },
            { n: 2, label: '2. 115 扫码' },
            { n: 3, label: '3. TG 与目录' },
          ].map((s) => (
            <div
              key={s.n}
              className={`text-center py-2 rounded-xl font-medium border ${
                step === s.n
                  ? 'bg-indigo-600 text-white border-indigo-600'
                  : step > s.n
                  ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                  : 'bg-slate-50 text-slate-400 border-slate-200'
              }`}
            >
              {s.label}
            </div>
          ))}
        </div>

        {/* Step 1: Web Admin Account */}
        {step === 1 && (
          <div className="space-y-4">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-800">
              <Shield className="w-4 h-4 text-indigo-600" />
              设置控制台登录账号与密码
            </div>
            <div>
              <label className="block text-xs text-slate-500 mb-1">管理员用户名</label>
              <input
                type="text"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-sm"
                placeholder="admin"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-500 mb-1">管理员密码（至少 6 位）</label>
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-sm"
                placeholder="请设置登录密码"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-500 mb-1">确认密码</label>
              <input
                type="password"
                value={confirmPwd}
                onChange={(e) => setConfirmPwd(e.target.value)}
                className="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-sm"
                placeholder="再次输入密码"
              />
            </div>
          </div>
        )}

        {/* Step 2: 115 AppID & QR */}
        {step === 2 && (
          <div className="space-y-4">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-800">
              <QrCode className="w-4 h-4 text-indigo-600" />
              绑定 115 开放平台（可选，可稍后在控制台配置）
            </div>
            <div>
              <label className="block text-xs text-slate-500 mb-1">
                115 AppID（在 open.115.com 申请）
              </label>
              <div className="flex gap-2">
                <input
                  type="text"
                  value={appId115}
                  onChange={(e) => setAppId115(e.target.value)}
                  className="flex-1 px-3.5 py-2.5 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-sm"
                  placeholder="例如：100195123"
                />
                <button
                  type="button"
                  onClick={startQr}
                  disabled={qrLoading}
                  className="px-4 py-2.5 rounded-xl bg-indigo-50 text-indigo-700 hover:bg-indigo-100 text-xs font-medium shrink-0"
                >
                  {qrLoading ? '生成中...' : '生成二维码'}
                </button>
              </div>
            </div>

            {qrSession?.qr_data_url && (
              <div className="flex flex-col items-center py-2 bg-slate-50 rounded-2xl border border-slate-200/80 p-4">
                <img
                  src={qrSession.qr_data_url}
                  alt="115 QR"
                  className="w-48 h-48 rounded-xl bg-white p-2 border border-slate-200"
                />
                <div
                  className={`mt-3 text-xs font-medium px-3 py-1 rounded-full flex items-center gap-1.5 ${
                    qrSession.status === 'authorized'
                      ? 'bg-emerald-50 text-emerald-700'
                      : 'bg-white text-slate-600 border border-slate-200'
                  }`}
                >
                  {qrSession.status === 'authorized' && <CheckCircle2 className="w-3.5 h-3.5" />}
                  {qrSession.message}
                </div>
              </div>
            )}
          </div>
        )}

        {/* Step 3: Optional TG Bot & Default Folder */}
        {step === 3 && (
          <div className="space-y-4">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2 text-sm font-semibold text-slate-800">
                <Send className="w-4 h-4 text-indigo-600" />
                Telegram Bot 与默认目录（均可选）
              </div>
              <label className="text-xs text-slate-600 inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={tgEnabled}
                  onChange={(e) => setTgEnabled(e.target.checked)}
                  className="accent-indigo-600"
                />
                启用 TG Bot
              </label>
            </div>

            {tgEnabled && (
              <div className="space-y-3 bg-slate-50 rounded-2xl p-3.5 border border-slate-200/70">
                <div>
                  <label className="block text-xs text-slate-500 mb-1">Bot Token（向 @BotFather 申请，留空则纯 Web 运行）</label>
                  <input
                    type="text"
                    value={botToken}
                    onChange={(e) => setBotToken(e.target.value)}
                    className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-white text-xs sm:text-sm font-mono"
                    placeholder="123456:ABC-DEF..."
                  />
                </div>
                <div>
                  <label className="block text-xs text-slate-500 mb-1">允许使用的 TG 用户 ID（多个用逗号分隔）</label>
                  <input
                    type="text"
                    value={allowedUsers}
                    onChange={(e) => setAllowedUsers(e.target.value)}
                    className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-white text-xs sm:text-sm"
                    placeholder="例如：123456789"
                  />
                </div>
              </div>
            )}

            <div>
              <label className="block text-xs text-slate-500 mb-1 flex items-center gap-1">
                <Folder className="w-3.5 h-3.5" /> 初始 115 默认下载目录（可在设置页添加更多分类）
              </label>
              <input
                type="text"
                value={defaultPath}
                onChange={(e) => setDefaultPath(e.target.value)}
                className="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-sm"
                placeholder="/115BotDownload"
              />
            </div>
          </div>
        )}

        {error && (
          <div className="text-xs text-rose-600 bg-rose-50 border border-rose-200 rounded-xl px-3.5 py-2.5">
            {error}
          </div>
        )}

        {/* 底部操作按钮 */}
        <div className="flex items-center justify-between gap-3 pt-2">
          {step > 1 ? (
            <button
              type="button"
              onClick={() => {
                setError('')
                setStep((step - 1) as 1 | 2)
              }}
              className="px-4 py-2.5 rounded-xl border border-slate-200 text-slate-700 hover:bg-slate-50 text-xs sm:text-sm font-medium inline-flex items-center gap-1"
            >
              <ArrowLeft className="w-4 h-4" /> 上一步
            </button>
          ) : (
            <div />
          )}

          {step === 1 && (
            <button
              type="button"
              onClick={nextFromStep1}
              className="min-h-[44px] px-6 py-2.5 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white text-sm font-medium inline-flex items-center gap-1.5"
            >
              下一步 <ArrowRight className="w-4 h-4" />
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
              className="min-h-[44px] px-6 py-2.5 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white text-sm font-medium inline-flex items-center gap-1.5"
            >
              {qrSession?.status === 'authorized' ? '下一步' : '跳过 / 下一步'} <ArrowRight className="w-4 h-4" />
            </button>
          )}

          {step === 3 && (
            <button
              type="button"
              onClick={finishSetup}
              disabled={submitting}
              className="min-h-[44px] px-6 py-2.5 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white text-sm font-medium inline-flex items-center gap-2 disabled:opacity-60"
            >
              {submitting && <Loader2 className="w-4 h-4 animate-spin" />}
              完成初始化并进入控制台
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
