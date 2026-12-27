import React, { useEffect, useRef, useState } from 'react'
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
  const [jumpInput, setJumpInput] = useState(String(safePage))
  const prevLoadingRef = useRef(loading)
  const submittingJumpRef = useRef(false)

  useEffect(() => {
    setJumpInput(String(safePage))
    submittingJumpRef.current = false
  }, [safePage])

  // P2-R05: When an async page jump finishes (success OR 503 failure), resync jumpInput to authoritative safePage
  useEffect(() => {
    if (prevLoadingRef.current && !loading) {
      submittingJumpRef.current = false
      setJumpInput(String(safePage))
    }
    prevLoadingRef.current = loading
  }, [loading, safePage])

  if (!leftSlot && !showPager) return null

  const commitJump = (source: 'enter' | 'blur') => {
    if (source === 'blur' && submittingJumpRef.current) {
      submittingJumpRef.current = false
      return
    }
    if (loading) return
    const parsed = Math.floor(Number(jumpInput))
    if (!Number.isFinite(parsed) || parsed < 1) {
      setJumpInput(String(safePage))
      return
    }
    const clamped = Math.max(1, Math.min(safeTotal, parsed))
    setJumpInput(String(clamped))
    if (clamped !== safePage) {
      if (source === 'enter') {
        submittingJumpRef.current = true
      }
      onPageChange(clamped)
    }
  }

  const isFloating = position === 'top' || position === 'bottom'
  const stickyCls =
    position === 'top'
      ? 'prism-sticky-dock sticky top-[64px] z-20 backdrop-blur-md rounded-2xl px-3.5 py-2.5'
      : position === 'bottom'
      ? 'prism-sticky-dock sticky bottom-[calc(62px+env(safe-area-inset-bottom))] md:bottom-3 z-20 backdrop-blur-md rounded-2xl px-3.5 py-2.5'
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
            className="prism-btn-secondary hidden sm:inline-flex items-center justify-center w-8 h-8 [@media(pointer:coarse)]:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] rounded-lg disabled:opacity-35 active:scale-[0.97]"
          >
            <ChevronsLeft className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            data-touch-target="true"
            disabled={safePage <= 1 || loading}
            onClick={() => onPageChange(safePage - 1)}
            className="prism-btn-secondary inline-flex items-center justify-center gap-0.5 h-8 max-sm:min-h-[44px] max-sm:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] [@media(pointer:coarse)]:min-w-[44px] px-2.5 rounded-lg disabled:opacity-35 active:scale-[0.97]"
          >
            <ChevronLeft className="w-3.5 h-3.5" />
            <span>上一页</span>
          </button>

          {safeTotal <= 5 ? (
            <>
              <nav
                aria-label="分页导航"
                className="hidden sm:inline-flex items-center gap-1"
              >
                {Array.from({ length: safeTotal }, (_, i) => i + 1).map((p) => {
                  const active = p === safePage
                  return (
                    <button
                      key={p}
                      type="button"
                      aria-label={`第 ${p} 页`}
                      aria-current={active ? 'page' : undefined}
                      disabled={loading}
                      onClick={() => onPageChange(p)}
                      className="h-8 w-8 [@media(pointer:coarse)]:min-h-[44px] [@media(pointer:coarse)]:min-w-[44px] px-2 rounded-lg text-xs font-medium tabular-nums transition-colors disabled:opacity-45 cursor-pointer"
                      style={
                        active
                          ? {
                              backgroundColor: 'var(--accent-soft)',
                              color: 'var(--accent)',
                              border: '1px solid var(--accent-border)',
                            }
                          : {
                              backgroundColor: 'var(--bg-subtle)',
                              color: 'var(--text-secondary)',
                              border: '1px solid var(--border-control)',
                            }
                      }
                    >
                      {p}
                    </button>
                  )
                })}
              </nav>
              <span
                className="sm:hidden px-1.5 font-mono font-medium tabular-nums"
                style={{ color: 'var(--text-secondary)' }}
              >
                {safePage} / {safeTotal}
              </span>
            </>
          ) : (
            <div className="inline-flex items-center gap-1">
              <input
                type="number"
                inputMode="numeric"
                min={1}
                max={safeTotal}
                aria-label="跳转页码"
                value={jumpInput}
                disabled={loading}
                onChange={(e) => {
                  submittingJumpRef.current = false
                  setJumpInput(e.target.value)
                }}
                onBlur={() => commitJump('blur')}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    commitJump('enter')
                  }
                }}
                className="prism-input !w-12 h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] px-1.5 text-center text-base sm:text-xs font-medium tabular-nums"
              />
              <span className="font-mono tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                / {safeTotal}
              </span>
            </div>
          )}

          <button
            type="button"
            data-touch-target="true"
            disabled={safePage >= safeTotal || loading}
            onClick={() => onPageChange(safePage + 1)}
            className="prism-btn-secondary inline-flex items-center justify-center gap-0.5 h-8 max-sm:min-h-[44px] max-sm:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] [@media(pointer:coarse)]:min-w-[44px] px-2.5 rounded-lg disabled:opacity-35 active:scale-[0.97]"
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
            className="prism-btn-secondary hidden sm:inline-flex items-center justify-center w-8 h-8 [@media(pointer:coarse)]:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] rounded-lg disabled:opacity-35 active:scale-[0.97]"
          >
            <ChevronsRight className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
    </div>
  )
}
