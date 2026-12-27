import React from 'react'

interface Props {
  checked: boolean
  disabled?: boolean
  onChange: (next: boolean) => void
  ariaLabel: string
}

export function EmeraldSwitch({ checked, disabled = false, onChange, ariaLabel }: Props) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={ariaLabel}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className="relative inline-flex h-5 w-9 shrink-0 items-center rounded-full cursor-pointer transition-[background-color,border-color,transform] duration-150 disabled:opacity-45 disabled:cursor-not-allowed active:scale-[0.97] disabled:active:scale-100 after:content-[''] after:absolute after:-inset-3.5"
      style={{
        backgroundColor: checked ? 'var(--accent-solid)' : 'var(--bg-subtle)',
        border: `1px solid ${checked ? 'var(--accent-solid)' : 'var(--border-control)'}`,
      }}
    >
      <span
        className="inline-block h-3.5 w-3.5 rounded-full transition-transform duration-150"
        style={{
          backgroundColor: checked ? 'var(--accent-solid-fg)' : 'var(--text-secondary)',
          transform: checked ? 'translateX(17px)' : 'translateX(2px)',
        }}
      />
    </button>
  )
}
