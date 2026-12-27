import React, { useEffect, useRef, useState } from 'react'
import { ChevronDown } from 'lucide-react'
import {
  consumePendingRevealSettingId,
  getPendingRevealSettingId,
  REVEAL_SETTING_EVENT,
} from '../hooks/useUrlRouter'

interface Props {
  title: string
  summary?: string
  icon?: React.ReactNode
  badge?: React.ReactNode
  headerRight?: React.ReactNode
  defaultOpen?: boolean
  settingId?: string
  scrollMarginClassName?: string
  className?: string
  children: React.ReactNode
}

/**
 * Progressive disclosure panel (defaultOpen = false) with smooth CSS Grid 0fr -> 1fr
 * expansion, native `inert` on collapsed body (zero stray Tab stops), and automatic
 * expansion when CommandPalette jumps to this panel or a nested [data-setting-id].
 */
export function CollapsiblePanel({
  title,
  summary,
  icon,
  badge,
  headerRight,
  defaultOpen = false,
  settingId,
  scrollMarginClassName = 'scroll-mt-24',
  className = '',
  children,
}: Props) {
  const [open, setOpen] = useState(defaultOpen)
  const rootRef = useRef<HTMLDivElement | null>(null)
  const bodyRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    const el = bodyRef.current as (HTMLDivElement & { inert?: boolean }) | null
    if (!el) return
    el.inert = !open
  }, [open])

  useEffect(() => {
    if (typeof window === 'undefined') return
    const checkAndReveal = (targetId: string | null | undefined) => {
      if (!targetId) return
      if (settingId && targetId === settingId) {
        setOpen(true)
        consumePendingRevealSettingId(targetId)
        return
      }
      if (rootRef.current?.querySelector(`[data-setting-id="${CSS.escape(targetId)}"]`)) {
        setOpen(true)
        consumePendingRevealSettingId(targetId)
      }
    }

    // Consume any pending reveal triggered before this lazy page/panel mounted
    checkAndReveal(getPendingRevealSettingId())

    const onReveal = (ev: Event) => {
      const targetId = (ev as CustomEvent<{ settingId?: string }>)?.detail?.settingId
      checkAndReveal(targetId)
    }
    window.addEventListener(REVEAL_SETTING_EVENT, onReveal)
    return () => window.removeEventListener(REVEAL_SETTING_EVENT, onReveal)
  }, [settingId])

  return (
    <div
      ref={rootRef}
      data-setting-id={settingId}
      className={`rounded-2xl overflow-hidden ${settingId ? scrollMarginClassName : ''} ${className}`.trim()}
      style={{
        backgroundColor: 'var(--bg-surface)',
        border: '1px solid var(--border-subtle)',
      }}
    >
      <div className="flex items-center justify-between gap-2 min-w-0">
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((v) => !v)}
          className="flex-1 min-w-0 min-h-[48px] px-4 sm:px-5 py-3.5 flex items-center justify-between gap-3 text-left transition-colors hover:bg-[var(--bg-subtle)] active:scale-[0.995]"
          style={{ color: 'var(--text-primary)' }}
        >
          <div className="flex items-center gap-2.5 min-w-0 flex-1">
            {icon && (
              <span className="shrink-0" style={{ color: 'var(--accent)' }}>
                {icon}
              </span>
            )}
            <div className="min-w-0 flex-1">
              <div className="flex flex-wrap items-center gap-2 min-w-0">
                <span className="text-sm font-semibold truncate">{title}</span>
                {badge}
              </div>
              {summary && (
                <div className="text-xs truncate mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                  {summary}
                </div>
              )}
            </div>
          </div>
          <ChevronDown
            className="w-4 h-4 shrink-0 transition-transform duration-200"
            style={{
              color: 'var(--text-secondary)',
              transform: open ? 'rotate(180deg)' : 'rotate(0deg)',
            }}
          />
        </button>
        {headerRight && <div className="pr-4 sm:pr-5 shrink-0 flex items-center gap-2">{headerRight}</div>}
      </div>

      <div
        ref={bodyRef}
        aria-hidden={!open}
        className="grid transition-[grid-template-rows,opacity] duration-[220ms]"
        style={{
          gridTemplateRows: open ? '1fr' : '0fr',
          opacity: open ? 1 : 0,
          transitionTimingFunction: 'cubic-bezier(0.23, 1, 0.32, 1)',
        }}
      >
        <div className="overflow-hidden">
          <div
            className="px-4 sm:px-5 pb-5 pt-4 space-y-4"
            style={{ borderTop: '1px solid var(--border-subtle)' }}
          >
            {children}
          </div>
        </div>
      </div>
    </div>
  )
}
