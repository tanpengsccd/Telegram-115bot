import React, { useEffect, useRef } from 'react'
import { Lock } from 'lucide-react'

export interface LockedControlGuardProps {
  /** Whether inner controls are genuinely locked (inert + aria-disabled). */
  locked: boolean
  /** Plain-language explanation (>=12px) visible outside the inert subtree. */
  reason: string
  /** Optional quick action label (e.g. "开启自动重试", "关闭隐私模式"). */
  actionLabel?: string
  /** Optional handler for the quick action button. */
  onAction?: () => void
  /** Disable the quick action button while an action is already in flight. */
  actionDisabled?: boolean
  /** Compact inline mode for tightly grouped controls. */
  compact?: boolean
  /** Optional extra classes on outer wrapper. */
  className?: string
  children: React.ReactNode
}

/**
 * Dependency & privacy lock guard:
 * - Applies native DOM `inert` + `aria-disabled` to the inner control subtree, preventing
 *   both pointer clicks AND keyboard Tab/Enter/Space penetration.
 * - Renders a clear >=12px focusable explanation bar outside the inert region so users
 *   always know WHY a control is locked and HOW to unlock it.
 */
export function LockedControlGuard({
  locked,
  reason,
  actionLabel,
  onAction,
  actionDisabled = false,
  compact = false,
  className = '',
  children,
}: LockedControlGuardProps) {
  const inertRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    const el = inertRef.current as (HTMLDivElement & { inert?: boolean }) | null
    if (!el) return
    el.inert = locked
  }, [locked])

  if (!locked) {
    return <div className={className}>{children}</div>
  }

  return (
    <div className={`space-y-2 ${className}`.trim()}>
      <div
        role="note"
        className={`rounded-xl flex flex-wrap items-center justify-between gap-2 text-xs leading-relaxed ${
          compact ? 'px-2.5 py-1.5' : 'px-3 py-2'
        }`}
        style={{
          backgroundColor: 'var(--bg-subtle)',
          border: '1px dashed var(--border-control, var(--border-strong))',
          color: 'var(--text-secondary)',
        }}
      >
        <span className="inline-flex items-center gap-1.5 min-w-0">
          <Lock className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--warning)' }} />
          <span>{reason}</span>
        </span>
        {actionLabel && onAction && (
          <button
            type="button"
            disabled={actionDisabled}
            onClick={onAction}
            className="min-h-[28px] px-2.5 py-1 rounded-lg text-xs font-medium shrink-0 transition-transform active:scale-[0.97] disabled:opacity-55 disabled:cursor-not-allowed"
            style={{
              backgroundColor: 'var(--bg-surface)',
              color: 'var(--accent)',
              border: '1px solid var(--border-control, var(--border-strong))',
            }}
          >
            {actionLabel}
          </button>
        )}
      </div>
      <div
        ref={inertRef}
        aria-disabled="true"
        className="opacity-50 select-none pointer-events-none transition-opacity duration-150"
      >
        {children}
      </div>
    </div>
  )
}
