import React from 'react'
import { EyeOff, ShieldCheck } from 'lucide-react'

interface Props {
  privacyMode: boolean
  onToggle: () => void
  /** 'pill' for desktop header next to ColorModeToggle, 'icon'/'icon-md'/'icon-lg' for compact mobile headers */
  variant?: 'pill' | 'icon' | 'icon-md' | 'icon-lg'
}

export function PrivacyModeToggle({ privacyMode, onToggle, variant = 'pill' }: Props) {
  const titleText = privacyMode
    ? '敏感信息脱敏模式：已开启（点击恢复明文）'
    : '敏感信息脱敏模式：未开启（点击隐藏账号、路径与资源名）'

  const activeStyle: React.CSSProperties = privacyMode
    ? {
        backgroundColor: 'var(--warning-soft)',
        color: 'var(--warning)',
        border: '1px solid var(--warning-border)',
      }
    : {
        backgroundColor: 'var(--bg-subtle)',
        color: 'var(--text-secondary)',
        border: '1px solid var(--border-strong, var(--border-subtle))',
      }

  if (variant === 'icon' || variant === 'icon-md' || variant === 'icon-lg') {
    const dimCls =
      variant === 'icon-lg'
        ? 'w-11 h-11 rounded-xl'
        : variant === 'icon-md'
        ? 'w-10 h-10 sm:w-11 sm:h-11 rounded-xl'
        : 'w-9 h-9 rounded-xl'
    return (
      <button
        type="button"
        aria-pressed={privacyMode}
        aria-label={titleText}
        title={titleText}
        onClick={onToggle}
        className={`${dimCls} inline-flex items-center justify-center shrink-0 transition-colors duration-150 active:scale-[0.97]`}
        style={activeStyle}
      >
        {privacyMode ? (
          <ShieldCheck className="w-4 h-4" />
        ) : (
          <EyeOff className="w-4 h-4" />
        )}
      </button>
    )
  }

  return (
    <button
      type="button"
      aria-pressed={privacyMode}
      aria-label={titleText}
      title={titleText}
      onClick={onToggle}
      className="h-8 px-2.5 rounded-xl text-xs font-medium inline-flex items-center gap-1.5 shrink-0 whitespace-nowrap transition-colors duration-150 active:scale-[0.97]"
      style={activeStyle}
    >
      {privacyMode ? (
        <ShieldCheck className="w-3.5 h-3.5 shrink-0" />
      ) : (
        <EyeOff className="w-3.5 h-3.5 shrink-0" />
      )}
      <span className="hidden xl:inline">{privacyMode ? '已脱敏' : '隐私脱敏'}</span>
    </button>
  )
}
