import React, { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Search, CornerDownLeft, ArrowUp, ArrowDown, X } from 'lucide-react'
import {
  getTopOverlayPriority,
  OVERLAY_PRIORITY,
  useOverlayLayer,
} from '../hooks/useOverlayLayer'

export interface CommandItem {
  id: string
  label: string
  breadcrumb?: string
  group: string
  keywords?: string[]
  shortcut?: string
  icon?: React.ReactNode
  onSelect: () => void
}

interface Props {
  open: boolean
  onOpenChange: (open: boolean) => void
  items: CommandItem[]
  placeholder?: string
}

function filterCommandItems(items: CommandItem[], rawQuery: string): CommandItem[] {
  const q = rawQuery.trim().toLowerCase()
  if (!q) return items
  const tokens = q.split(/\s+/).filter(Boolean)
  return items.filter((item) => {
    const hay = [
      item.label,
      item.breadcrumb || '',
      item.group,
      ...(item.keywords || []),
    ]
      .join(' ')
      .toLowerCase()
    return tokens.every((tk) => hay.includes(tk))
  })
}

export function CommandPalette({
  open,
  onOpenChange,
  items,
  placeholder = '搜索页面、设置项或执行命令…',
}: Props) {
  const [query, setQuery] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')
  const [activeIndex, setActiveIndex] = useState(0)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)
  const dialogRef = useRef<HTMLDivElement | null>(null)
  const isComposingRef = useRef(false)

  // Global Cmd+K / Ctrl+K toggle (disabled while a higher-priority overlay > 70 is active)
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        if (getTopOverlayPriority() > OVERLAY_PRIORITY.COMMAND_PALETTE) {
          e.preventDefault()
          return
        }
        e.preventDefault()
        onOpenChange(!open)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open, onOpenChange])

  // Unified priority-aware overlay stack: Escape, focus trap & body scroll lock
  useOverlayLayer(open, () => onOpenChange(false), {
    priority: OVERLAY_PRIORITY.COMMAND_PALETTE,
    containerRef: dialogRef,
  })

  useEffect(() => {
    if (!open) return
    setQuery('')
    setDebouncedQuery('')
    setActiveIndex(0)

    const raf = window.requestAnimationFrame(() => {
      inputRef.current?.focus()
    })

    return () => {
      window.cancelAnimationFrame(raf)
    }
  }, [open])

  // 120ms debounce for smooth typing when filtering large command sets
  useEffect(() => {
    if (!query.trim()) {
      setDebouncedQuery('')
      return
    }
    const timer = window.setTimeout(() => {
      setDebouncedQuery(query)
    }, 120)
    return () => window.clearTimeout(timer)
  }, [query])

  const filtered = useMemo(
    () => filterCommandItems(items, debouncedQuery),
    [items, debouncedQuery],
  )

  useEffect(() => {
    setActiveIndex(0)
  }, [debouncedQuery])

  useEffect(() => {
    if (!open || !listRef.current) return
    const activeEl = listRef.current.querySelector(`[data-cmd-index="${activeIndex}"]`) as HTMLElement | null
    if (activeEl) {
      activeEl.scrollIntoView({ block: 'nearest' })
    }
  }, [activeIndex, open])

  const grouped = useMemo(() => {
    const groups: Array<{ name: string; entries: Array<{ item: CommandItem; flatIndex: number }> }> = []
    const map = new Map<string, Array<{ item: CommandItem; flatIndex: number }>>()
    filtered.forEach((item, idx) => {
      let arr = map.get(item.group)
      if (!arr) {
        arr = []
        map.set(item.group, arr)
        groups.push({ name: item.group, entries: arr })
      }
      arr.push({ item, flatIndex: idx })
    })
    return groups
  }, [filtered])

  const executeItem = (item: CommandItem) => {
    onOpenChange(false)
    window.requestAnimationFrame(() => {
      item.onSelect()
    })
  }

  const handleInputKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (isComposingRef.current || e.nativeEvent.isComposing || e.keyCode === 229) {
      return
    }
    if (e.key === 'Enter') {
      e.preventDefault()
      // Always compute synchronously against the latest raw `query` so fast Enter never runs a stale debounced item
      if (query !== debouncedQuery) {
        const liveFiltered = filterCommandItems(items, query)
        const target = liveFiltered[0]
        if (target) executeItem(target)
      } else {
        const target = filtered[activeIndex] ?? filtered[0]
        if (target) executeItem(target)
      }
      return
    }
    if (filtered.length === 0) return
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setActiveIndex((prev) => (prev + 1) % filtered.length)
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setActiveIndex((prev) => (prev - 1 + filtered.length) % filtered.length)
    } else if (e.key === 'Home') {
      e.preventDefault()
      setActiveIndex(0)
    } else if (e.key === 'End') {
      e.preventDefault()
      setActiveIndex(filtered.length - 1)
    }
  }

  if (!open || typeof document === 'undefined') return null

  return createPortal(
    <div
      ref={dialogRef}
      tabIndex={-1}
      className="fixed inset-0 z-[70] flex items-start justify-center pt-[10vh] sm:pt-[14vh] px-4 focus:outline-none"
      style={{
        backgroundColor: 'rgba(6, 8, 12, 0.62)',
        backdropFilter: 'blur(4px)',
        WebkitBackdropFilter: 'blur(4px)',
      }}
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onOpenChange(false)
      }}
      role="dialog"
      aria-modal="true"
      aria-label="全局命令面板"
    >
      <div
        className="w-full max-w-[580px] rounded-2xl overflow-hidden flex flex-col max-h-[72vh]"
        style={{
          backgroundColor: 'var(--bg-elevated)',
          border: '1px solid var(--border-control, var(--border-strong))',
          boxShadow: '0 24px 64px -16px rgba(0, 0, 0, 0.55)',
        }}
      >
        {/* Search Input Row */}
        <div
          className="flex items-center gap-3 px-4 h-13 shrink-0 transition-shadow focus-within:ring-2 focus-within:ring-inset focus-within:ring-[var(--accent)]"
          style={{ borderBottom: '1px solid var(--border-subtle)' }}
        >
          <Search className="w-4 h-4 shrink-0" style={{ color: 'var(--accent)' }} />
          <input
            ref={inputRef}
            type="text"
            role="combobox"
            aria-expanded="true"
            aria-controls="cmd-palette-listbox"
            aria-activedescendant={filtered[activeIndex] ? `cmd-opt-${filtered[activeIndex].id}` : undefined}
            value={query}
            onCompositionStart={() => {
              isComposingRef.current = true
            }}
            onCompositionEnd={() => {
              isComposingRef.current = false
            }}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleInputKeyDown}
            placeholder={placeholder}
            className="flex-1 bg-transparent text-base sm:text-sm focus:outline-none"
            style={{ color: 'var(--text-primary)' }}
          />
          {query && (
            <button
              type="button"
              onClick={() => {
                setQuery('')
                setDebouncedQuery('')
                inputRef.current?.focus()
              }}
              className="min-w-[32px] min-h-[32px] inline-flex items-center justify-center rounded-lg transition-colors active:scale-95"
              style={{ color: 'var(--text-secondary)' }}
              aria-label="清空搜索"
            >
              <X className="w-4 h-4" />
            </button>
          )}
          <kbd
            className="hidden sm:inline-flex items-center px-1.5 py-0.5 text-xs font-mono rounded-md"
            style={{
              backgroundColor: 'var(--bg-subtle)',
              color: 'var(--text-secondary)',
              border: '1px solid var(--border-subtle)',
            }}
          >
            ESC
          </kbd>
        </div>

        {/* Command List */}
        <div
          ref={listRef}
          id="cmd-palette-listbox"
          role="listbox"
          className="overflow-y-auto p-2 flex-1 space-y-2"
        >
          {grouped.length === 0 ? (
            <div className="py-10 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
              没有匹配的导航、设置项或快捷命令
            </div>
          ) : (
            grouped.map((g) => (
              <div key={g.name}>
                <div
                  className="px-2.5 py-1 text-xs font-medium"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  {g.name}
                </div>
                <div className="space-y-0.5">
                  {g.entries.map(({ item, flatIndex }) => {
                    const active = flatIndex === activeIndex
                    return (
                      <button
                        key={item.id}
                        id={`cmd-opt-${item.id}`}
                        type="button"
                        role="option"
                        aria-selected={active}
                        data-cmd-index={flatIndex}
                        onMouseEnter={() => setActiveIndex(flatIndex)}
                        onClick={() => executeItem(item)}
                        className="w-full min-h-[44px] flex items-center justify-between gap-3 px-2.5 py-2 rounded-xl text-left transition-colors active:scale-[0.99]"
                        style={{
                          backgroundColor: active ? 'var(--accent-soft)' : 'transparent',
                          color: active ? 'var(--text-primary)' : 'var(--text-secondary)',
                        }}
                      >
                        <div className="flex items-center gap-2.5 min-w-0">
                          {item.icon && (
                            <span
                              className="shrink-0"
                              style={{ color: active ? 'var(--accent)' : 'var(--text-secondary)' }}
                            >
                              {item.icon}
                            </span>
                          )}
                          <div className="min-w-0">
                            <div className="text-sm font-medium truncate" style={{ color: 'var(--text-primary)' }}>
                              {item.label}
                            </div>
                            {item.breadcrumb && (
                              <div className="text-xs truncate" style={{ color: 'var(--text-secondary)' }}>
                                {item.breadcrumb}
                              </div>
                            )}
                          </div>
                        </div>
                        <div className="flex items-center gap-1.5 shrink-0">
                          {item.shortcut && (
                            <kbd
                              className="px-1.5 py-0.5 text-xs font-mono rounded"
                              style={{
                                backgroundColor: 'var(--bg-subtle)',
                                color: 'var(--text-secondary)',
                                border: '1px solid var(--border-subtle)',
                              }}
                            >
                              {item.shortcut}
                            </kbd>
                          )}
                          {active && (
                            <CornerDownLeft className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                          )}
                        </div>
                      </button>
                    )
                  })}
                </div>
              </div>
            ))
          )}
        </div>

        {/* Footer keyboard legend */}
        <div
          className="px-4 py-2 flex items-center justify-between text-xs shrink-0"
          style={{
            borderTop: '1px solid var(--border-subtle)',
            backgroundColor: 'var(--bg-subtle)',
            color: 'var(--text-secondary)',
          }}
        >
          <div className="flex items-center gap-3">
            <span className="inline-flex items-center gap-1">
              <ArrowUp className="w-3 h-3" />
              <ArrowDown className="w-3 h-3" />
              选择
            </span>
            <span className="inline-flex items-center gap-1">
              <CornerDownLeft className="w-3 h-3" />
              执行
            </span>
          </div>
          <span className="tabular-nums">共 {filtered.length} 项</span>
        </div>
      </div>
    </div>,
    document.body,
  )
}
