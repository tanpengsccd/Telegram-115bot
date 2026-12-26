import React from 'react'
import { Check } from 'lucide-react'

export interface ThemedCheckboxProps {
  checked: boolean
  onChange: (next: boolean) => void
  label?: React.ReactNode
  description?: React.ReactNode
  disabled?: boolean
  ariaLabel?: string
  className?: string
}

/**
 * Consistent design-system checkbox consuming semantic tokens (replaces raw browser checkboxes).
 * Includes >=44px coarse-pointer hit area via transparent pseudo-element and crisp 2px focus ring.
 */
export function ThemedCheckbox({
  checked,
  onChange,
  label,
  description,
  disabled = false,
  ariaLabel,
  className = '',
}: ThemedCheckboxProps) {
  return (
    <label
      className={`inline-flex items-start gap-2.5 select-none ${
        disabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'
      } ${className}`.trim()}
    >
      <button
        type="button"
        role="checkbox"
        aria-checked={checked}
        aria-label={ariaLabel}
        disabled={disabled}
        onClick={() => {
          if (!disabled) onChange(!checked)
        }}
        className="relative mt-0.5 inline-flex items-center justify-center w-[18px] h-[18px] rounded-[5px] shrink-0 transition-colors duration-150 active:scale-[0.95] disabled:cursor-not-allowed disabled:active:scale-100 after:content-[''] after:absolute after:-inset-[15px]"
        style={{
          backgroundColor: checked ? 'var(--accent-solid)' : 'var(--bg-subtle)',
          border: `1.5px solid ${
            checked ? 'var(--accent-solid)' : 'var(--border-control, var(--border-strong))'
          }`,
          color: checked ? 'var(--accent-solid-fg)' : 'transparent',
        }}
      >
        <Check className="w-3 h-3 stroke-[3]" />
      </button>
      {(label || description) && (
        <span className="min-w-0 space-y-0.5">
          {label && (
            <span className="block text-xs sm:text-[13px] font-medium leading-snug" style={{ color: 'var(--text-primary)' }}>
              {label}
            </span>
          )}
          {description && (
            <span className="block text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
              {description}
            </span>
          )}
        </span>
      )}
    </label>
  )
}
