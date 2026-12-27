import React, { useState } from 'react'
import { Lock, User, Eye, EyeOff, Loader2, ArrowRight } from 'lucide-react'
import { motion } from 'motion/react'
import { api, type ThemeMode } from '@shared/api/client'
import { getPrivacySafeErrorMessage, usePrivacyMode } from '@shared/hooks/usePrivacyMode'
import { EmeraldBrandMark } from '../components/EmeraldBrandMark'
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
      setError('请输入管理员账号与密码')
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
    <div className="min-h-screen em-canvas flex flex-col items-center justify-center px-4 py-8 relative">
      <div className="fixed top-4 right-4 z-20">
        <ColorModeToggle mode={colorMode} onChange={onColorModeChange} />
      </div>

      <motion.div
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        transition={{ duration: 0.18, ease: [0.23, 1, 0.32, 1] }}
        className="w-full max-w-[404px]"
      >
        <div className="em-panel rounded-2xl !p-6 sm:!p-7 space-y-6">
          <div className="flex items-center gap-3.5">
            <EmeraldBrandMark size={44} />
            <div className="min-w-0">
              <h1 className="text-lg font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
                Telegram-115Bot
              </h1>
              <p className="text-xs mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                Emerald Command · 翡翠精密工作台
              </p>
            </div>
          </div>

          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="space-y-1.5">
              <label
                htmlFor="em-login-user"
                className="block text-xs font-medium"
                style={{ color: 'var(--text-secondary)' }}
              >
                管理员账号
              </label>
              <div className="relative">
                <User
                  className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
                  style={{ color: 'var(--text-muted)' }}
                />
                <input
                  id="em-login-user"
                  type="text"
                  autoComplete="username"
                  value={username}
                  onChange={(e) => {
                    setUsername(e.target.value)
                    if (error) setError('')
                  }}
                  placeholder="admin"
                  className="em-input h-10 pl-9 pr-3 text-base sm:text-sm"
                />
              </div>
            </div>

            <div className="space-y-1.5">
              <label
                htmlFor="em-login-pwd"
                className="block text-xs font-medium"
                style={{ color: 'var(--text-secondary)' }}
              >
                登录密码
              </label>
              <div className="relative">
                <Lock
                  className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
                  style={{ color: 'var(--text-muted)' }}
                />
                <input
                  id="em-login-pwd"
                  type={showPwd ? 'text' : 'password'}
                  autoComplete="current-password"
                  value={password}
                  onChange={(e) => {
                    setPassword(e.target.value)
                    if (error) setError('')
                  }}
                  placeholder="请输入登录密码"
                  className="em-input h-10 pl-9 pr-10 text-base sm:text-sm"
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

            {error && (
              <div
                role="alert"
                className="rounded-xl px-3.5 py-2.5 text-xs leading-relaxed font-medium"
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
              className="em-btn-primary w-full h-10 rounded-xl text-sm inline-flex items-center justify-center gap-2 disabled:opacity-60"
            >
              {loading ? (
                <>
                  <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin shrink-0" />
                  <span>验证登录中…</span>
                </>
              ) : (
                <>
                  <span>登录工作台</span>
                  <ArrowRight className="w-4 h-4 shrink-0" />
                </>
              )}
            </button>
          </form>

          <div
            className="pt-4 text-xs leading-relaxed space-y-1.5"
            style={{ borderTop: '1px solid var(--border-subtle)', color: 'var(--text-secondary)' }}
          >
            <p className="text-balance">
              首次部署未设置 <code style={{ color: 'var(--text-primary)' }}>web.password</code> 时，初始随机密码会打印在服务端启动日志中。
            </p>
            <p>
              应急兜底通道：
              <a
                href="/?theme=obsidian-prism"
                className="underline underline-offset-2 font-medium"
                style={{ color: 'var(--accent-ink)' }}
              >
                切回官方默认皮肤（Obsidian Prism）
              </a>
            </p>
          </div>
        </div>
      </motion.div>
    </div>
  )
}
