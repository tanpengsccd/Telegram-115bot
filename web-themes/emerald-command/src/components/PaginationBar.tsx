import React from 'react'
import { ChevronLeft, ChevronRight, ChevronsLeft, ChevronsRight, Loader2 } from 'lucide-react'

interface Props {
  page: number
  totalPages: number
  totalCount?: number
  loading?: boolean
  onPageChange: (page: number) => void
  position?: 'top' | 'bottom' | 'inline'
  leftSlot?: React.ReactNode
}

export function PaginationBar({
  page,
  totalPages,
  totalCount,
  loading = false,
  onPageChange,
  position = 'inline',
  leftSlot,
}: Props) {
  const safeTotal = Math.max(1, totalPages || 1)
  const safePage = Math.max(1, Math.min(page || 1, safeTotal))
  const showPager = safeTotal > 1

  if (!leftSlot && !showPager) return null

  const isSticky = position === 'top' || position === 'bottom'
  const stickyStyle: React.CSSProperties =
    position === 'top'
      ? {
          top: 'var(--em-sticky-top)',
          backgroundColor: 'var(--bg-glass)',
          backdropFilter: 'blur(12px)',
          WebkitBackdropFilter: 'blur(12px)',
          boxShadow: 'var(--floating-bar-shadow)',
          border: '1px solid var(--border-strong)',
        }
      : position === 'bottom'
      ? {
          bottom: 'var(--em-sticky-bottom)',
          backgroundColor: 'var(--bg-glass)',
          backdropFilter: 'blur(12px)',
          WebkitBackdropFilter: 'blur(12px)',
          boxShadow: 'var(--floating-bar-shadow)',
          border: '1px solid var(--border-strong)',
        }
      : {
          backgroundColor: 'var(--bg-subtle)',
          border: '1px solid var(--border-strong)',
        }

  return (
    <div
      className={`${
        isSticky ? 'em-sticky-dock sticky z-20 rounded-xl px-3.5 py-2' : 'rounded-lg px-3 py-1.5'
      } flex flex-wrap items-center justify-between gap-2.5 text-xs`}
      style={stickyStyle}
    >
      <div className="flex flex-wrap items-center gap-2 min-w-0">
        {leftSlot || (
          <span className="tabular-nums" style={{ color: 'var(--text-secondary)' }}>
            {typeof totalCount === 'number' ? `共 ${totalCount} 条 · ` : ''}第 {safePage} / {safeTotal} 页
          </span>
        )}
      </div>

      {showPager && (
        <div className="flex items-center gap-1.5 ml-auto shrink-0">
          {/* Fixed-width spinner slot prevents horizontal jumping during page transitions */}
          <span className="w-5 h-5 inline-flex items-center justify-center shrink-0" aria-hidden={!loading}>
            {loading && (
              <Loader2
                data-loading-spinner="true"
                className="w-3.5 h-3.5 animate-spin"
                style={{ color: 'var(--accent)' }}
              />
            )}
          </span>
          <button
            type="button"
            disabled={safePage <= 1 || loading}
            onClick={() => onPageChange(1)}
            title="首页"
            aria-label="首页"
            className="em-btn-secondary em-coarse-target hidden sm:inline-flex items-center justify-center w-8 h-8 rounded-lg active:scale-[0.97] disabled:opacity-35"
          >
            <ChevronsLeft className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            disabled={safePage <= 1 || loading}
            onClick={() => onPageChange(safePage - 1)}
            className="em-btn-secondary em-coarse-target inline-flex items-center justify-center gap-0.5 h-8 px-2.5 rounded-lg active:scale-[0.97] disabled:opacity-35"
          >
            <ChevronLeft className="w-3.5 h-3.5" />
            <span>上一页</span>
          </button>

          <select
            aria-label="跳转页码"
            value={safePage}
            disabled={loading}
            onChange={(e) => onPageChange(Number(e.target.value))}
            className="em-input em-coarse-target !w-auto h-8 px-2 text-base sm:text-xs font-medium tabular-nums"
          >
            {Array.from({ length: safeTotal }, (_, i) => i + 1).map((p) => (
              <option key={p} value={p}>
                {p} / {safeTotal}
              </option>
            ))}
          </select>

          <button
            type="button"
            disabled={safePage >= safeTotal || loading}
            onClick={() => onPageChange(safePage + 1)}
            className="em-btn-secondary em-coarse-target inline-flex items-center justify-center gap-0.5 h-8 px-2.5 rounded-lg active:scale-[0.97] disabled:opacity-35"
          >
            <span>下一页</span>
            <ChevronRight className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            disabled={safePage >= safeTotal || loading}
            onClick={() => onPageChange(safeTotal)}
            title="末页"
            aria-label="末页"
            className="em-btn-secondary em-coarse-target hidden sm:inline-flex items-center justify-center w-8 h-8 rounded-lg active:scale-[0.97] disabled:opacity-35"
          >
            <ChevronsRight className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
    </div>
  )
}
