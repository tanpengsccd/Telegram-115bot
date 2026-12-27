import React, { useEffect, useRef, useState } from 'react'
import { X } from 'lucide-react'
import { usePrivacyMode } from '../hooks/usePrivacyMode'

interface Props {
  values: string[]
  onChange: (next: string[]) => void
  placeholder?: string
  validate?: (token: string) => string | null
  ariaLabel?: string
  formatDisplay?: (token: string) => string
  readOnly?: boolean
  disabled?: boolean
}

export function TagChipInput({
  values,
  onChange,
  placeholder = '输入后按回车或逗号添加',
  validate,
  ariaLabel,
  formatDisplay,
  readOnly = false,
  disabled = false,
}: Props) {
  const { privacyMode } = usePrivacyMode()
  const [draft, setDraft] = useState('')
  const [error, setError] = useState<string | null>(null)
  const isComposingRef = useRef(false)
  const locked = readOnly || disabled

  // P1-R06: Immediately clear unsaved draft & validation error when locked or entering privacy mode
  useEffect(() => {
    if (locked || privacyMode) {
      setError(null)
      setDraft('')
    }
  }, [locked, privacyMode])

  const commitTokens = (raw: string) => {
    if (locked) return
    const parts = raw
      .split(/[\s,;，；\n]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    if (parts.length === 0) return

    const next = [...values]
    let firstErr: string | null = null

    for (const part of parts) {
      if (validate) {
        const msg = validate(part)
        if (msg) {
          // P1-R06: NEVER echo raw user input (e.g. mistakenly pasted token) into validation alert
          if (!firstErr) firstErr = `输入格式无效：${msg}`
          continue
        }
      }
      if (!next.includes(part)) {
        next.push(part)
      }
    }

    setError(firstErr)
    if (next.length !== values.length) {
      onChange(next)
    }
    setDraft('')
  }

  const removeAt = (idx: number) => {
    if (locked) return
    onChange(values.filter((_, i) => i !== idx))
  }

  return (
    <div className="space-y-1.5">
      <div
        className={`min-h-[42px] px-2.5 py-1.5 rounded-xl flex flex-wrap items-center gap-1.5 transition-[border-color,box-shadow] duration-150 ${
          locked
            ? 'cursor-not-allowed opacity-70'
            : 'cursor-text focus-within:ring-2 focus-within:ring-[var(--accent)] focus-within:ring-offset-1 focus-within:ring-offset-[var(--bg-surface)]'
        }`}
        style={{
          backgroundColor: 'var(--bg-subtle)',
          border: `1px solid ${
            error ? 'var(--danger)' : 'var(--border-control, var(--border-strong))'
          }`,
        }}
      >
        {values.map((val, idx) => {
          const shown = formatDisplay ? formatDisplay(val) : val
          return (
            <span
              key={val}
              className="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg text-xs font-mono"
              style={{
                backgroundColor: 'var(--bg-elevated)',
                border: '1px solid var(--border-control, var(--border-strong))',
                color: 'var(--text-primary)',
              }}
            >
              <span>{shown}</span>
              {!locked && (
                <button
                  type="button"
                  onClick={() => removeAt(idx)}
                  className="p-0.5 rounded transition-transform active:scale-95 hover:opacity-80"
                  style={{ color: 'var(--text-secondary)' }}
                  aria-label={`移除 ${shown}`}
                >
                  <X className="w-3 h-3" />
                </button>
              )}
            </span>
          )
        })}
        {!locked ? (
          <input
            type="text"
            aria-label={ariaLabel}
            aria-invalid={error ? 'true' : undefined}
            value={draft}
            onCompositionStart={() => {
              isComposingRef.current = true
            }}
            onCompositionEnd={(e) => {
              isComposingRef.current = false
              const v = e.currentTarget.value
              if (/[,;，；\n]/.test(v)) {
                commitTokens(v)
              }
            }}
            onChange={(e) => {
              const v = e.target.value
              if (!isComposingRef.current && /[,;，；\n]/.test(v)) {
                commitTokens(v)
              } else {
                setDraft(v)
                if (error) setError(null)
              }
            }}
            onBlur={() => {
              if (draft.trim()) commitTokens(draft)
            }}
            onPaste={(e) => {
              const text = e.clipboardData.getData('text')
              if (/[\s,;，；\n]/.test(text)) {
                e.preventDefault()
                commitTokens(text)
              }
            }}
            onKeyDown={(e) => {
              if (isComposingRef.current || e.nativeEvent.isComposing || e.keyCode === 229) {
                return
              }
              if (e.key === 'Enter' || e.key === 'Tab') {
                if (draft.trim()) {
                  e.preventDefault()
                  commitTokens(draft)
                }
              } else if (e.key === 'Backspace' && !draft && values.length > 0) {
                removeAt(values.length - 1)
              }
            }}
            placeholder={values.length === 0 ? placeholder : '继续添加…'}
            className="flex-1 min-w-[120px] bg-transparent text-base sm:text-sm font-mono focus:outline-none py-1 px-1"
            style={{ color: 'var(--text-primary)' }}
          />
        ) : (
          values.length === 0 && (
            <span className="text-xs px-1 py-1" style={{ color: 'var(--text-secondary)' }}>
              暂无允许用户 ID（当前处于锁定态）
            </span>
          )
        )}
      </div>
      {error && !locked && !privacyMode && (
        <div role="alert" className="text-xs font-medium" style={{ color: 'var(--danger)' }}>
          {error}
        </div>
      )}
    </div>
  )
}
