import React, { useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { AlertTriangle, ShieldAlert, Info, Loader2, X } from 'lucide-react'
import { OVERLAY_PRIORITY, useOverlayLayer } from '../hooks/useOverlayLayer'

export interface DangerConfirmProps {
  open: boolean
  title: string
  description: string
  targetLabel?: string
  consequences?: string[]
  confirmLabel: string
  loadingLabel?: string
  cancelLabel?: string
  tone?: 'danger' | 'warning' | 'info'
  confirmPhrase?: string
  loading?: boolean
  onConfirm: () => void | Promise<void>
  onCancel: () => void
}

export function DangerConfirmModal({
  open,
  title,
  description,
  targetLabel,
  consequences,
  confirmLabel,
  loadingLabel = '执行中…',
  cancelLabel = '取消',
  tone = 'danger',
  confirmPhrase,
  loading = false,
  onConfirm,
  onCancel,
}: DangerConfirmProps) {
  const [typed, setTyped] = useState('')
  const dialogRef = useRef<HTMLDivElement | null>(null)

  useOverlayLayer(
    open,
    () => {
      if (!loading) onCancel()
    },
    {
      priority: OVERLAY_PRIORITY.CONFIRM,
      containerRef: dialogRef,
    },
  )

  useEffect(() => {
    if (open) setTyped('')
  }, [open])

  if (!open || typeof document === 'undefined') return null

  const phraseMatched = !confirmPhrase || typed.trim() === confirmPhrase
  const canConfirm = phraseMatched && !loading

  const toneStyles =
    tone === 'danger'
      ? {
          iconBg: 'var(--danger-soft)',
          iconColor: 'var(--danger)',
          btnBg: 'var(--danger-solid, var(--danger))',
          btnFg: 'var(--danger-solid-fg, #FFFFFF)',
          Icon: ShieldAlert,
        }
      : tone === 'warning'
      ? {
          iconBg: 'var(--warning-soft)',
          iconColor: 'var(--warning)',
          btnBg: 'var(--warning-solid, var(--warning))',
          btnFg: 'var(--warning-solid-fg, #FFFFFF)',
          Icon: AlertTriangle,
        }
      : {
          iconBg: 'var(--accent-soft)',
          iconColor: 'var(--accent)',
          btnBg: 'var(--accent-solid)',
          btnFg: 'var(--accent-solid-fg)',
          Icon: Info,
        }

  const ToneIcon = toneStyles.Icon

  return createPortal(
    <div
      ref={dialogRef}
      tabIndex={-1}
      className="fixed inset-0 z-[80] flex items-center justify-center p-3 sm:p-4 overflow-y-auto focus:outline-none"
      style={{
        backgroundColor: 'rgba(6, 8, 12, 0.65)',
        backdropFilter: 'blur(4px)',
        WebkitBackdropFilter: 'blur(4px)',
      }}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !loading) onCancel()
      }}
      role="dialog"
      aria-modal="true"
      aria-labelledby="danger-confirm-title"
    >
      <div
        className="w-full max-w-[460px] max-h-[90vh] max-h-[90dvh] rounded-2xl flex flex-col overflow-hidden relative"
        style={{
          backgroundColor: 'var(--bg-elevated)',
          border: '1px solid var(--border-control, var(--border-strong))',
          boxShadow: '0 24px 64px -16px rgba(0, 0, 0, 0.6)',
        }}
      >
        {/* Fixed Header */}
        <div className="px-5 pt-5 pb-3 sm:px-6 sm:pt-6 shrink-0 relative">
          <button
            type="button"
            disabled={loading}
            onClick={onCancel}
            className="absolute right-3 top-3 min-w-[36px] min-h-[36px] rounded-xl inline-flex items-center justify-center transition-colors hover:bg-[var(--bg-subtle)] active:scale-95 disabled:opacity-45"
            style={{ color: 'var(--text-secondary)' }}
            aria-label="关闭确认窗口"
          >
            <X className="w-4 h-4" />
          </button>

          <div className="flex items-start gap-3.5 pr-8">
            <div
              className="w-10 h-10 rounded-xl flex items-center justify-center shrink-0"
              style={{ backgroundColor: toneStyles.iconBg, color: toneStyles.iconColor }}
            >
              <ToneIcon className="w-5 h-5" />
            </div>
            <div className="space-y-1.5 min-w-0">
              <h3
                id="danger-confirm-title"
                className="text-base font-semibold leading-snug"
                style={{ color: 'var(--text-primary)' }}
              >
                {title}
              </h3>
              <p className="text-xs sm:text-sm leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                {description}
              </p>
            </div>
          </div>
        </div>

        {/* Scrollable Details & Phrase Body */}
        {(targetLabel || (consequences && consequences.length > 0) || confirmPhrase) && (
          <div className="flex-1 min-h-0 overflow-y-auto px-5 sm:px-6 py-1.5 space-y-3.5">
            {targetLabel && (
              <div
                className="rounded-xl px-3.5 py-2.5 text-xs font-mono break-all"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px solid var(--border-subtle)',
                  color: 'var(--text-primary)',
                }}
              >
                目标对象：{targetLabel}
              </div>
            )}

            {consequences && consequences.length > 0 && (
              <ul
                className="rounded-xl px-3.5 py-2.5 space-y-1.5 text-xs leading-relaxed list-disc list-inside"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px solid var(--border-subtle)',
                  color: 'var(--text-secondary)',
                }}
              >
                {consequences.map((c, i) => (
                  <li key={i} className="break-words">{c}</li>
                ))}
              </ul>
            )}

            {confirmPhrase && (
              <div className="space-y-1.5 pb-1">
                <label htmlFor="danger-confirm-phrase" className="block text-xs" style={{ color: 'var(--text-secondary)' }}>
                  请输入 <code className="font-mono font-semibold" style={{ color: 'var(--danger)' }}>{confirmPhrase}</code> 以解锁确认按钮
                </label>
                <input
                  id="danger-confirm-phrase"
                  type="text"
                  value={typed}
                  onChange={(e) => setTyped(e.target.value)}
                  placeholder={confirmPhrase}
                  className="w-full min-h-[40px] px-3 py-2 rounded-xl text-base sm:text-sm font-mono transition-shadow focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[var(--accent)]"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-control, var(--border-strong))',
                    color: 'var(--text-primary)',
                  }}
                />
              </div>
            )}
          </div>
        )}

        {/* Fixed Action Footer */}
        <div
          className="px-5 py-4 sm:px-6 shrink-0 flex flex-wrap items-center justify-end gap-2.5"
          style={{ borderTop: '1px solid var(--border-subtle)' }}
        >
          <button
            type="button"
            disabled={loading}
            onClick={onCancel}
            className="min-h-[40px] px-4 py-2 rounded-xl text-xs sm:text-sm font-medium transition-transform active:scale-[0.97] disabled:opacity-50"
            style={{
              backgroundColor: 'var(--bg-subtle)',
              border: '1px solid var(--border-control, var(--border-strong))',
              color: 'var(--text-primary)',
            }}
          >
            {cancelLabel}
          </button>
          <button
            type="button"
            disabled={!canConfirm}
            onClick={() => void onConfirm()}
            className="min-h-[40px] min-w-[120px] px-4 py-2 rounded-xl text-xs sm:text-sm font-semibold inline-flex items-center justify-center gap-1.5 transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed disabled:active:scale-100"
            style={{
              backgroundColor: toneStyles.btnBg,
              color: toneStyles.btnFg,
            }}
          >
            {loading && <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin shrink-0" />}
            <span>{loading ? loadingLabel : confirmLabel}</span>
          </button>
        </div>
      </div>
    </div>,
    document.body,
  )
}
