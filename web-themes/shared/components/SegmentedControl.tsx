import React, { useRef } from 'react'

export interface SegmentedOption<T extends string> {
  value: T
  label: string
  icon?: React.ReactNode
  badge?: string | number
  title?: string
}

interface Props<T extends string> {
  ariaLabel: string
  value: T
  options: Array<SegmentedOption<T>>
  onChange: (next: T) => void
  size?: 'sm' | 'md'
  iconOnly?: boolean
  disabled?: boolean
  className?: string
}

export function SegmentedControl<T extends string>({
  ariaLabel,
  value,
  options,
  onChange,
  size = 'md',
  iconOnly = false,
  disabled = false,
  className = '',
}: Props<T>) {
  // P1-UI01: Guarantee >= 44x44px touch target on coarse-pointer devices & narrow viewports while staying compact on desktop
  const heightCls =
    size === 'sm'
      ? 'h-8 max-sm:min-h-[44px] max-sm:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] [@media(pointer:coarse)]:min-w-[44px] text-xs'
      : 'h-9 max-sm:min-h-[44px] max-sm:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] [@media(pointer:coarse)]:min-w-[44px] text-xs sm:text-[13px]'
  const btnRefs = useRef<Array<HTMLButtonElement | null>>([])

  const moveFocus = (nextIdx: number) => {
    const target = options[nextIdx]
    if (!target || disabled) return
    onChange(target.value)
    btnRefs.current[nextIdx]?.focus()
  }

  const handleKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, idx: number) => {
    if (disabled || options.length === 0) return
    if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
      e.preventDefault()
      moveFocus((idx + 1) % options.length)
    } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
      e.preventDefault()
      moveFocus((idx - 1 + options.length) % options.length)
    } else if (e.key === 'Home') {
      e.preventDefault()
      moveFocus(0)
    } else if (e.key === 'End') {
      e.preventDefault()
      moveFocus(options.length - 1)
    }
  }

  return (
    <div
      role="radiogroup"
      aria-label={ariaLabel}
      aria-disabled={disabled || undefined}
      className={`inline-flex items-center p-0.5 rounded-xl gap-0.5 ${
        disabled ? 'opacity-60' : ''
      } ${className}`.trim()}
      style={{
        backgroundColor: 'var(--bg-subtle)',
        border: '1px solid var(--border-control, var(--border-strong))',
      }}
    >
      {options.map((opt, idx) => {
        const checked = opt.value === value
        return (
          <button
            key={opt.value}
            ref={(el) => {
              btnRefs.current[idx] = el
            }}
            type="button"
            role="radio"
            aria-checked={checked}
            aria-label={iconOnly ? opt.label : undefined}
            title={opt.title || opt.label}
            disabled={disabled}
            tabIndex={disabled ? -1 : checked ? 0 : -1}
            onKeyDown={(e) => handleKeyDown(e, idx)}
            onClick={() => {
              if (!disabled) onChange(opt.value)
            }}
            className={`${heightCls} ${
              iconOnly ? 'px-2.5' : 'px-3'
            } rounded-[10px] font-medium inline-flex items-center justify-center gap-1.5 whitespace-nowrap transition-[background-color,color,transform] duration-150 active:scale-[0.97] disabled:cursor-not-allowed disabled:active:scale-100`}
            style={{
              backgroundColor: checked ? 'var(--bg-elevated)' : 'transparent',
              color: checked ? 'var(--text-primary)' : 'var(--text-secondary)',
              boxShadow: checked ? '0 1px 3px rgba(0,0,0,0.18)' : 'none',
              border: checked
                ? '1px solid var(--border-control, var(--border-strong))'
                : '1px solid transparent',
            }}
          >
            {opt.icon && (
              <span style={{ color: checked ? 'var(--accent)' : 'inherit' }}>
                {opt.icon}
              </span>
            )}
            {!iconOnly && <span>{opt.label}</span>}
            {typeof opt.badge !== 'undefined' && (
              <span
                className="px-1.5 py-0.2 rounded-full text-xs tabular-nums"
                style={{
                  backgroundColor: checked ? 'var(--accent-soft)' : 'var(--bg-surface)',
                  color: checked ? 'var(--accent)' : 'var(--text-secondary)',
                }}
              >
                {opt.badge}
              </span>
            )}
          </button>
        )
      })}
    </div>
  )
}
