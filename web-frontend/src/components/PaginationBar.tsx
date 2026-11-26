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

export default function PaginationBar({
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

  if (!leftSlot && !showPager) {
    return null
  }

  const posClass =
    position === 'top'
      ? 'sticky top-[57px] md:top-2 z-20 bg-white/95 backdrop-blur-md border border-slate-200/90 shadow-sm rounded-2xl px-3.5 py-2.5'
      : position === 'bottom'
      ? 'sticky bottom-[66px] md:bottom-2 z-20 bg-white/95 backdrop-blur-md border border-slate-200/90 shadow-sm rounded-2xl px-3.5 py-2.5'
      : 'bg-slate-50/90 border border-slate-200/80 rounded-xl px-3 py-2'

  return (
    <div className={`${posClass} flex flex-wrap items-center justify-between gap-2.5 text-xs`}>
      <div className="flex flex-wrap items-center gap-2 min-w-0">
        {leftSlot || (
          <span className="text-slate-500">
            {typeof totalCount === 'number' ? `共 ${totalCount} 条 · ` : ''}第 {safePage} / {safeTotal} 页
          </span>
        )}
      </div>

      {showPager && (
        <div className="flex items-center gap-1.5 ml-auto shrink-0">
          {loading && <Loader2 className="w-3.5 h-3.5 animate-spin text-indigo-600 mr-1" />}
          <button
            type="button"
            disabled={safePage <= 1 || loading}
            onClick={() => onPageChange(1)}
            title="首页"
            className="hidden sm:inline-flex items-center justify-center p-1.5 rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-50 disabled:opacity-40"
          >
            <ChevronsLeft className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            disabled={safePage <= 1 || loading}
            onClick={() => onPageChange(safePage - 1)}
            className="inline-flex items-center gap-0.5 px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white text-slate-700 hover:bg-slate-50 disabled:opacity-40 font-medium"
          >
            <ChevronLeft className="w-3.5 h-3.5" />
            <span>上一页</span>
          </button>

          <select
            aria-label="跳转页码"
            value={safePage}
            disabled={loading}
            onChange={(e) => onPageChange(Number(e.target.value))}
            className="px-2 py-1.5 rounded-lg border border-slate-200 bg-white text-slate-700 font-medium focus:outline-none focus:ring-2 focus:ring-indigo-500"
          >
            {Array.from({ length: safeTotal }, (_, i) => i + 1).map((p) => (
              <option key={p} value={p}>
                {p} / {safeTotal} 页
              </option>
            ))}
          </select>

          <button
            type="button"
            disabled={safePage >= safeTotal || loading}
            onClick={() => onPageChange(safePage + 1)}
            className="inline-flex items-center gap-0.5 px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white text-slate-700 hover:bg-slate-50 disabled:opacity-40 font-medium"
          >
            <span>下一页</span>
            <ChevronRight className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            disabled={safePage >= safeTotal || loading}
            onClick={() => onPageChange(safeTotal)}
            title="末页"
            className="hidden sm:inline-flex items-center justify-center p-1.5 rounded-lg border border-slate-200 bg-white text-slate-600 hover:bg-slate-50 disabled:opacity-40"
          >
            <ChevronsRight className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
    </div>
  )
}
