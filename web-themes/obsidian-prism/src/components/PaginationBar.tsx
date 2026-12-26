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

  const isFloating = position === 'top' || position === 'bottom'
  const stickyCls =
    position === 'top'
      ? 'sticky top-[64px] z-20 backdrop-blur-md rounded-2xl px-3.5 py-2.5'
      : position === 'bottom'
      ? 'sticky bottom-[calc(62px+env(safe-area-inset-bottom))] md:bottom-3 z-20 backdrop-blur-md rounded-2xl px-3.5 py-2.5'
      : 'rounded-xl px-3 py-2'

  return (
    <div
      className={`${stickyCls} flex flex-wrap items-center justify-between gap-2.5 text-xs`}
      style={{
        backgroundColor: isFloating ? 'var(--bg-elevated)' : 'var(--bg-subtle)',
        border: `1px solid ${isFloating ? 'var(--border-control)' : 'var(--border-subtle)'}`,
        boxShadow: isFloating ? 'var(--dock-shadow)' : 'none',
        backdropFilter: isFloating ? 'blur(12px)' : undefined,
        WebkitBackdropFilter: isFloating ? 'blur(12px)' : undefined,
      }}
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
          {/* Fixed-width loading slot prevents pagination controls from shifting */}
          <span
            className="w-4 h-4 inline-flex items-center justify-center shrink-0"
            aria-hidden={!loading}
          >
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
            className="prism-btn-secondary relative hidden sm:inline-flex items-center justify-center w-8 h-8 rounded-lg disabled:opacity-35 active:scale-[0.97] after:content-[''] after:absolute after:-inset-1.5 sm:after:inset-0"
          >
            <ChevronsLeft className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            disabled={safePage <= 1 || loading}
            onClick={() => onPageChange(safePage - 1)}
            className="prism-btn-secondary relative inline-flex items-center gap-0.5 h-8 px-2.5 rounded-lg disabled:opacity-35 active:scale-[0.97] after:content-[''] after:absolute after:-inset-1.5 sm:after:inset-0"
          >
            <ChevronLeft className="w-3.5 h-3.5" />
            <span>上一页</span>
          </button>

          <select
            aria-label="跳转页码"
            value={safePage}
            disabled={loading}
            onChange={(e) => onPageChange(Number(e.target.value))}
            className="prism-input !w-auto h-8 px-2 text-base sm:text-xs font-medium tabular-nums"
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
            className="prism-btn-secondary relative inline-flex items-center gap-0.5 h-8 px-2.5 rounded-lg disabled:opacity-35 active:scale-[0.97] after:content-[''] after:absolute after:-inset-1.5 sm:after:inset-0"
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
            className="prism-btn-secondary relative hidden sm:inline-flex items-center justify-center w-8 h-8 rounded-lg disabled:opacity-35 active:scale-[0.97] after:content-[''] after:absolute after:-inset-1.5 sm:after:inset-0"
          >
            <ChevronsRight className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
    </div>
  )
}
