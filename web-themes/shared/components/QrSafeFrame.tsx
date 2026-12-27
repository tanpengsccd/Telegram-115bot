import React from 'react'
import { AlertTriangle, Loader2, RefreshCw } from 'lucide-react'
import { getPrivacySafeMessage, usePrivacyMode } from '../hooks/usePrivacyMode'

interface Props {
  src?: string
  alt?: string
  size?: number
  caption?: string
  /** Fixed-dimension state machine prevents height jump across loading/ready/error. */
  state?: 'loading' | 'ready' | 'error'
  loadingLabel?: string
  errorMessage?: string
  onRetry?: () => void
  retrying?: boolean
}

/**
 * Pure-white anti-inversion QR protection shell with fixed outer dimensions across
 * loading, ready, and error states (zero CLS jump in QR modals and setup wizard).
 */
export function QrSafeFrame({
  src,
  alt = '115 扫码登录二维码',
  size = 208,
  caption,
  state,
  loadingLabel = '正在生成 115 二维码…',
  errorMessage = '二维码加载失败或已过期',
  onRetry,
  retrying = false,
}: Props) {
  const { privacyMode } = usePrivacyMode()
  const effectiveState: 'loading' | 'ready' | 'error' =
    state ?? (src ? 'ready' : 'loading')
  const safeErrorMessage = getPrivacySafeMessage(
    '二维码加载失败或已过期，请重新生成',
    errorMessage,
    privacyMode,
  )
  const frameOuter = size + 34 // 208 + 32px padding (p-4) + 2px border = 242px

  return (
    <div className="inline-flex flex-col items-center gap-2 max-w-full">
      {effectiveState === 'ready' && src ? (
        <div
          data-darkreader-ignore=""
          className="rounded-2xl p-3 sm:p-4 shadow-md flex items-center justify-center shrink-0 max-w-full aspect-square"
          style={{
            width: `min(${frameOuter}px, 100%)`,
            height: 'auto',
            maxHeight: `${frameOuter}px`,
            backgroundColor: '#ffffff',
            colorScheme: 'light',
            isolation: 'isolate',
            filter: 'none',
            border: '1px solid #cbd5e1',
          }}
        >
          <img
            src={src}
            alt={alt}
            width={size}
            height={size}
            data-darkreader-ignore=""
            className="block rounded-lg select-none max-w-full h-auto aspect-square"
            style={{
              width: `min(${size}px, 100%)`,
              backgroundColor: '#ffffff',
              filter: 'none',
              imageRendering: 'pixelated',
            }}
          />
        </div>
      ) : effectiveState === 'error' ? (
        <div
          className="rounded-2xl p-4 sm:p-5 flex flex-col items-center justify-center gap-3 text-center shrink-0 max-w-full aspect-square"
          style={{
            width: `min(${frameOuter}px, 100%)`,
            maxHeight: `${frameOuter}px`,
            backgroundColor: 'var(--danger-soft)',
            border: '1px solid var(--danger-border)',
            color: 'var(--danger)',
          }}
          role="alert"
        >
          <AlertTriangle className="w-7 h-7 shrink-0" />
          <div className="text-xs leading-relaxed font-medium">{safeErrorMessage}</div>
          {onRetry && (
            <button
              type="button"
              disabled={retrying}
              onClick={onRetry}
              className="min-h-[44px] sm:min-h-[36px] min-w-[116px] px-3 py-1.5 rounded-xl text-xs font-medium inline-flex items-center justify-center gap-1.5 transition-transform active:scale-[0.97] disabled:opacity-50"
              style={{
                backgroundColor: 'var(--bg-surface)',
                color: 'var(--text-primary)',
                border: '1px solid var(--border-control, var(--border-strong))',
              }}
            >
              <RefreshCw
                data-loading-spinner={retrying ? 'true' : undefined}
                className={`w-3.5 h-3.5 ${retrying ? 'animate-spin' : ''}`}
              />
              {retrying ? '生成中…' : '重新生成'}
            </button>
          )}
        </div>
      ) : (
        <div
          className="rounded-2xl p-4 sm:p-5 flex flex-col items-center justify-center gap-3 text-center shrink-0 max-w-full aspect-square"
          style={{
            width: `min(${frameOuter}px, 100%)`,
            maxHeight: `${frameOuter}px`,
            backgroundColor: 'var(--bg-subtle)',
            border: '1px solid var(--border-subtle)',
            color: 'var(--text-secondary)',
          }}
          aria-busy="true"
        >
          <Loader2
            data-loading-spinner="true"
            className="w-7 h-7 animate-spin"
            style={{ color: 'var(--accent)' }}
          />
          <span className="text-xs leading-relaxed">{loadingLabel}</span>
        </div>
      )}

      {caption && (
        <span className="text-xs text-center leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
          {caption}
        </span>
      )}
    </div>
  )
}
