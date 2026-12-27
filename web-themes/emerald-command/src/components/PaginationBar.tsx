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
            className="em-btn-secondary em-coarse-target hidden sm:inline-flex items-center justify-center w-8 h-8 [@media(pointer:coarse)]:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] rounded-lg active:scale-[0.97] disabled:opacity-35"
          >
            <ChevronsLeft className="w-3.5 h-3.5" />
          </button>
          <button
            type="button"
            disabled={safePage <= 1 || loading}
            onClick={() => onPageChange(safePage - 1)}
            className="em-btn-secondary em-coarse-target inline-flex items-center justify-center gap-0.5 h-8 max-sm:min-h-[44px] max-sm:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] [@media(pointer:coarse)]:min-w-[44px] px-2.5 rounded-lg active:scale-[0.97] disabled:opacity-35"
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
                      className="em-coarse-target h-8 w-8 [@media(pointer:coarse)]:min-h-[44px] [@media(pointer:coarse)]:min-w-[44px] px-2 rounded-lg text-xs font-medium tabular-nums transition-colors disabled:opacity-45 cursor-pointer"
                      style={
                        active
                          ? {
                              backgroundColor: 'var(--accent-soft)',
                              color: 'var(--accent-ink)',
                              border: '1px solid var(--accent-border)',
                            }
                          : {
                              backgroundColor: 'var(--bg-surface)',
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
                className="em-input em-coarse-target !w-12 h-8 max-sm:min-h-[44px] [@media(pointer:coarse)]:min-h-[44px] px-1.5 text-center text-base sm:text-xs font-medium tabular-nums"
              />
              <span className="font-mono tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                / {safeTotal}
              </span>
            </div>
          )}

          <button
            type="button"
            disabled={safePage >= safeTotal || loading}
            onClick={() => onPageChange(safePage + 1)}
            className="em-btn-secondary em-coarse-target inline-flex items-center justify-center gap-0.5 h-8 max-sm:min-h-[44px] max-sm:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] [@media(pointer:coarse)]:min-w-[44px] px-2.5 rounded-lg active:scale-[0.97] disabled:opacity-35"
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
            className="em-btn-secondary em-coarse-target hidden sm:inline-flex items-center justify-center w-8 h-8 [@media(pointer:coarse)]:min-w-[44px] [@media(pointer:coarse)]:min-h-[44px] rounded-lg active:scale-[0.97] disabled:opacity-35"
          >
            <ChevronsRight className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
    </div>
  )
}
