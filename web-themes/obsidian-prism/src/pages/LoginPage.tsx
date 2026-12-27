import React, { useState } from 'react'
import { Lock, User, Eye, EyeOff, Loader2, ArrowRight } from 'lucide-react'
import { motion } from 'motion/react'
import { api, type ThemeMode } from '@shared/api/client'
import { getPrivacySafeErrorMessage, usePrivacyMode } from '@shared/hooks/usePrivacyMode'
import { PrismBrandMark } from '../components/PrismBrandMark'
import { ColorModeToggle } from '../components/ColorModeToggle'

interface Props {
  onSuccess: (username: string) => void
  colorMode: ThemeMode
  onColorModeChange: (next: ThemeMode) => void
}

export default function LoginPage({ onSuccess, colorMode, onColorModeChange }: Props) {
  const { privacyMode } = usePrivacyMode()
  const [username, setUsername] = useState('admin')
  const [password, setPassword] = useState('')
  const [showPwd, setShowPwd] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (loading) return
    if (!username.trim() || !password) {
      setError('请输入用户名和密码')
      return
    }
    setLoading(true)
    setError('')
    try {
      const res = await api.login(username.trim(), password)
      onSuccess(res.username)
    } catch (err: any) {
      setError(err?.message || '登录失败，请检查账号和密码')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="min-h-screen prism-canvas flex flex-col items-center justify-center px-4 py-8 relative">
      {/* Top-right compact theme switcher */}
      <div className="fixed top-4 right-4 z-20">
        <ColorModeToggle mode={colorMode} onChange={onColorModeChange} />
      </div>

      <motion.div
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        transition={{ duration: 0.22, ease: [0.23, 1, 0.32, 1] }}
        className="w-full max-w-[400px]"
      >
        <div
          className="rounded-3xl p-1.5"
          style={{
            backgroundColor: 'var(--bg-subtle)',
            border: '1px solid var(--border-subtle)',
          }}
        >
          <div className="prism-card prism-card-accent rounded-[20px] !p-6 sm:!p-7 space-y-6">
            <div className="flex flex-col items-center text-center gap-3">
              <PrismBrandMark size={46} />
              <div className="space-y-1">
                <h1 className="text-xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
                  Telegram-115Bot
                </h1>
                <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                  115 离线下载与任务指挥控制台
                </p>
              </div>
            </div>

            <form onSubmit={handleSubmit} className="space-y-4">
              <div className="space-y-1.5">
                <label
                  htmlFor="login-username"
                  className="block text-xs font-medium"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  管理员账号
                </label>
                <div className="relative">
                  <User
                    className="w-4 h-4 absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none"
                    style={{ color: 'var(--text-muted)' }}
                  />
                  <input
                    id="login-username"
                    type="text"
                    autoComplete="username"
                    value={username}
                    onChange={(e) => {
                      setUsername(e.target.value)
                      if (error) setError('')
                    }}
                    placeholder="admin"
                    className="prism-input h-11 pl-10 pr-3.5 text-base sm:text-sm"
                  />
                </div>
              </div>

              <div className="space-y-1.5">
                <label
                  htmlFor="login-password"
                  className="block text-xs font-medium"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  登录密码
                </label>
                <div className="relative">
                  <Lock
                    className="w-4 h-4 absolute left-3.5 top-1/2 -translate-y-1/2 pointer-events-none"
                    style={{ color: 'var(--text-muted)' }}
                  />
                  <input
                    id="login-password"
                    type={showPwd ? 'text' : 'password'}
                    autoComplete="current-password"
                    value={password}
                    onChange={(e) => {
                      setPassword(e.target.value)
                      if (error) setError('')
                    }}
                    placeholder="请输入登录密码"
                    className="prism-input h-11 pl-10 pr-11 text-base sm:text-sm"
                  />
                  <button
                    type="button"
                    data-touch-target="true"
                    onClick={() => setShowPwd((v) => !v)}
                    aria-label={showPwd ? '隐藏密码' : '显示密码'}
                    className="absolute right-1.5 top-1/2 -translate-y-1/2 w-9 h-9 rounded-lg inline-flex items-center justify-center cursor-pointer transition-transform active:scale-[0.95]"
                    style={{ color: 'var(--text-secondary)' }}
                  >
                    {showPwd ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
                  </button>
                </div>
              </div>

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
                  {getPrivacySafeErrorMessage(error, '登录失败，请检查账号或凭据后重试', privacyMode)}
                </div>
              )}

              <button
                type="submit"
                disabled={loading}
                className="prism-btn-primary w-full h-11 rounded-xl text-sm flex items-center justify-center gap-2 disabled:opacity-60"
              >
                {loading ? (
                  <>
                    <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin shrink-0" />
                    <span>验证登录中…</span>
                  </>
                ) : (
                  <>
                    <span>进入控制台</span>
                    <ArrowRight className="w-4 h-4 shrink-0" />
                  </>
                )}
              </button>
            </form>

            <div
              className="pt-4 text-xs leading-relaxed text-center space-y-1.5"
              style={{ borderTop: '1px solid var(--border-subtle)', color: 'var(--text-secondary)' }}
            >
              <p className="text-balance">
                首次运行若未配置 <code style={{ color: 'var(--text-primary)' }}>web.password</code>，初始密码输出于服务端启动日志
              </p>
              <p>
                Obsidian Prism · 官方默认安全兜底皮肤（
                <a href="/?theme=obsidian-prism" className="underline underline-offset-2 font-mono" style={{ color: 'var(--accent)' }}>
                  /?theme=obsidian-prism
                </a>
                ）
              </p>
            </div>
          </div>
        </div>
      </motion.div>
    </div>
  )
}
