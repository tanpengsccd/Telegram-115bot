import React, { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  RefreshCw,
  RotateCcw,
  Trash2,
  X,
  CheckCircle2,
  Clock,
  AlertCircle,
  AlertTriangle,
  Loader2,
  Radio,
  CheckSquare,
  Square,
  ListChecks,
  Eye,
  Search,
  WifiOff,
  Columns3,
} from 'lucide-react'
import { toast } from 'sonner'
import { motion } from 'motion/react'
import {
  api,
  getCachedTasks,
  setCachedTasks,
  type TaskDetailResponse,
  type TasksListResponse,
  type UnifiedTaskItem,
} from '@shared/api/client'
import type { TaskFilter } from '@shared/hooks/useUrlRouter'
import { SegmentedControl } from '@shared/components/SegmentedControl'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { OVERLAY_PRIORITY, useOverlayLayer } from '@shared/hooks/useOverlayLayer'
import {
  maskLink,
  maskPath,
  maskResourceName,
  maskText,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { PaginationBar } from '../components/PaginationBar'
import { ColumnResizeHandle } from '../components/ColumnResizeHandle'
import { useColumnWidths, type ColumnWidthDef } from '../hooks/useColumnWidths'

interface Props {
  initialFilter?: TaskFilter
  onFilterChange?: (next: TaskFilter) => void
}

const LIST_PAGE_SIZE = 20

type TasksColKey = 'status' | 'title' | 'progress' | 'ratio' | 'retry' | 'created'

const TASKS_ACTION_COL_WIDTH = 160
const BATCH_SELECT_COL_WIDTH = 44

const TASKS_COLUMNS: ReadonlyArray<ColumnWidthDef<TasksColKey>> = [
  { key: 'status', label: '状态', defaultWidth: 92, minWidth: 82, maxWidth: 150 },
  { key: 'title', label: '任务组名称 / 阶段', minWidth: 196, maxWidth: 760, flex: true },
  { key: 'progress', label: '完成进度', defaultWidth: 128, minWidth: 104, maxWidth: 240 },
  { key: 'ratio', label: '成功 / 总数', defaultWidth: 96, minWidth: 84, maxWidth: 160 },
  { key: 'retry', label: '重试状态', defaultWidth: 128, minWidth: 100, maxWidth: 240 },
  { key: 'created', label: '创建时间', defaultWidth: 140, minWidth: 116, maxWidth: 220 },
]

function getCategoryMeta(cat: string) {
  switch (cat) {
    case 'run':
      return {
        label: '进行中',
        bg: 'var(--info-soft)',
        fg: 'var(--info)',
        border: 'var(--info-border)',
        bar: 'var(--info)',
        rowClass: 'em-row-info',
      }
    case 'retry':
      return {
        label: '待重试',
        bg: 'var(--warning-soft)',
        fg: 'var(--warning)',
        border: 'var(--warning-border)',
        bar: 'var(--warning)',
        rowClass: 'em-row-warning',
      }
    case 'fail':
      return {
        label: '已失败',
        bg: 'var(--danger-soft)',
        fg: 'var(--danger)',
        border: 'var(--danger-border)',
        bar: 'var(--danger)',
        rowClass: 'em-row-danger',
      }
    default:
      return {
        label: '已完成',
        bg: 'var(--success-soft)',
        fg: 'var(--success)',
        border: 'var(--success-border)',
        bar: 'var(--accent)',
        rowClass: 'em-row-success',
      }
  }
}

interface ConfirmAction {
  title: string
  description: string
  targetLabel?: string
  confirmLabel: string
  tone: 'danger' | 'warning' | 'info'
  run: () => Promise<void>
}

function TasksTableSkeleton() {
  return (
    <div className="p-4 space-y-2.5" aria-busy="true" aria-label="正在加载任务队列">
      {[1, 2, 3, 4, 5].map((row) => (
        <div
          key={row}
          className="h-11 rounded-lg animate-pulse"
          style={{ backgroundColor: 'var(--bg-subtle)' }}
        />
      ))}
    </div>
  )
}

function DrawerSkeleton() {
  return (
    <div className="space-y-3" aria-busy="true" aria-label="正在读取磁力明细">
      <div className="h-16 rounded-xl animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
      {[1, 2, 3, 4, 5].map((n) => (
        <div key={n} className="h-12 rounded-lg animate-pulse" style={{ backgroundColor: 'var(--bg-subtle)' }} />
      ))}
    </div>
  )
}

export default function TasksPage({ initialFilter, onFilterChange }: Props) {
  const { privacyMode } = usePrivacyMode()
  const initialCache = getCachedTasks()

  const [filter, setFilter] = useState<TaskFilter>(initialFilter || 'all')
  const [searchInput, setSearchInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')
  const [page, setPage] = useState(1)
  const [queueData, setQueueData] = useState<TasksListResponse | null>(initialCache)
  const [loading, setLoading] = useState(!initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [sseStatus, setSseStatus] = useState<'connecting' | 'connected' | 'disconnected'>('connecting')
  const [sseNonce, setSseNonce] = useState(0)

  // Version/sequence guards prevent stale REST response from overwriting fresher SSE push
  const sseVersionRef = useRef(0)
  const queueSeqRef = useRef(0)

  // On-demand batch mode (OFF by default for clean browsing)
  const [batchMode, setBatchMode] = useState(false)
  const [selectedGroups, setSelectedGroups] = useState<Set<string>>(new Set())
  const [batchBusy, setBatchBusy] = useState(false)

  // Slide-over magnet detail drawer
  const [detailTarget, setDetailTarget] = useState<{ kind: string; id: string } | null>(null)
  const [detailData, setDetailData] = useState<TaskDetailResponse | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [detailMode, setDetailMode] = useState<'all' | 'failed'>('all')
  const [detailPage, setDetailPage] = useState(1)
  const [detailLoading, setDetailLoading] = useState(false)
  const detailSeqRef = useRef(0)

  // Independent per-row retry locks
  const [retryingIds, setRetryingIds] = useState<Set<string>>(new Set())
  const drawerRef = useRef<HTMLDivElement | null>(null)

  // Unified DangerConfirmModal
  const [confirmState, setConfirmState] = useState<ConfirmAction | null>(null)
  const [confirmBusy, setConfirmBusy] = useState(false)

  // Persistent resizable desktop column widths
  const {
    widths: colWidths,
    isCustomized: isColsCustomized,
    hasFlexOverride,
    activeKey: resizingCol,
    startResize,
    handleKeyResize,
    resetColumn,
    resetAll: resetAllColWidths,
    getMinTableWidth,
  } = useColumnWidths<TasksColKey>({
    storageKey: 'em_tasks_col_widths_v1',
    columns: TASKS_COLUMNS,
  })

  const tasksMinTableWidth = getMinTableWidth(
    TASKS_ACTION_COL_WIDTH + (batchMode ? BATCH_SELECT_COL_WIDTH : 0),
  )

  // Sync URL ?filter= changes (e.g. from Dashboard KPI click or browser back/forward)
  useEffect(() => {
    const resolved: TaskFilter = initialFilter || 'all'
    setFilter((prev) => (prev === resolved ? prev : resolved))
    setPage(1)
    setSelectedGroups(new Set())
  }, [initialFilter])

  // Debounce local search input (200ms)
  useEffect(() => {
    const t = window.setTimeout(() => {
      setDebouncedQuery(searchInput.trim().toLowerCase())
      setPage(1)
    }, 200)
    return () => window.clearTimeout(t)
  }, [searchInput])

  const fetchQueue = async () => {
    const seq = ++queueSeqRef.current
    const startSseVersion = sseVersionRef.current
    setLoading(true)
    setLoadError(null)
    try {
      const res = await api.listTasks('all', 200)
      if (seq !== queueSeqRef.current) return
      // Discard older REST payload if a newer SSE push arrived mid-flight
      if (sseVersionRef.current > startSseVersion) return
      setCachedTasks(res)
      setQueueData(res)
    } catch (err: any) {
      if (seq !== queueSeqRef.current) return
      const msg = err?.message || '加载任务队列失败'
      setLoadError(msg)
      toast.error(msg)
    } finally {
      if (seq === queueSeqRef.current) {
        setLoading(false)
      }
    }
  }

  useEffect(() => {
    void fetchQueue()
    setSseStatus('connecting')
    const es = new EventSource('/api/v1/events/stream', { withCredentials: true })
    es.onopen = () => setSseStatus('connected')
    es.onerror = () => setSseStatus('disconnected')
    es.addEventListener('tasks', (ev: MessageEvent) => {
      try {
        const parsed = JSON.parse(ev.data) as TasksListResponse
        sseVersionRef.current += 1
        setCachedTasks(parsed)
        setQueueData(parsed)
        setLoadError(null)
        setLoading(false)
        setSseStatus('connected')
      } catch {}
    })
    return () => es.close()
  }, [sseNonce])

  const closeDetail = () => {
    detailSeqRef.current += 1
    setDetailTarget(null)
    setDetailData(null)
    setDetailError(null)
  }

  useOverlayLayer(Boolean(detailTarget), closeDetail, {
    priority: OVERLAY_PRIORITY.DRAWER,
    containerRef: drawerRef,
  })

  const allTasks = queueData?.tasks || []
  const visibleTasks = useMemo(() => {
    const byStatus = filter === 'all' ? allTasks : allTasks.filter((t) => t.category === filter)
    if (!debouncedQuery) return byStatus
    return byStatus.filter((t) => {
      const haystack = `${t.title || ''} ${t.id || ''} ${t.stage || ''}`.toLowerCase()
      return haystack.includes(debouncedQuery)
    })
  }, [allTasks, filter, debouncedQuery])

  const counts = queueData?.counts || { all: 0, run: 0, retry: 0, done: 0, fail: 0 }

  const totalPages = Math.max(1, Math.ceil(visibleTasks.length / LIST_PAGE_SIZE))
  const safePage = Math.min(page, totalPages)
  const pageTasks = visibleTasks.slice((safePage - 1) * LIST_PAGE_SIZE, safePage * LIST_PAGE_SIZE)

  useEffect(() => {
    if (page > totalPages) setPage(totalPages)
  }, [page, totalPages])

  const selectableGroupIds = pageTasks.filter((t) => t.kind === 'group').map((t) => t.id)
  const allPageSelected =
    selectableGroupIds.length > 0 && selectableGroupIds.every((id) => selectedGroups.has(id))
  const selectedCount = selectedGroups.size

  const handleFilterChange = (next: TaskFilter) => {
    setFilter(next)
    setPage(1)
    setSelectedGroups(new Set())
    onFilterChange?.(next)
  }

  const toggleGroupSelect = (gid: string) => {
    setSelectedGroups((prev) => {
      const next = new Set(prev)
      if (next.has(gid)) next.delete(gid)
      else next.add(gid)
      return next
    })
  }

  const toggleSelectAllPage = () => {
    if (allPageSelected) {
      setSelectedGroups((prev) => {
        const next = new Set(prev)
        selectableGroupIds.forEach((id) => next.delete(id))
        return next
      })
    } else {
      setSelectedGroups((prev) => {
        const next = new Set(prev)
        selectableGroupIds.forEach((id) => next.add(id))
        return next
      })
    }
  }

  const loadDetail = async (
    kind: string,
    id: string,
    targetPage = 1,
    mode: 'all' | 'failed' = 'all',
  ) => {
    const seq = ++detailSeqRef.current
    setDetailLoading(true)
    setDetailError(null)
    try {
      const res =
        kind === 'live' ? await api.getLiveTask(id) : await api.getGroupDetail(id, targetPage, mode)
      if (seq !== detailSeqRef.current) return
      setDetailData(res)
    } catch (err: any) {
      if (seq !== detailSeqRef.current) return
      const msg = err?.message || '获取任务明细失败'
      setDetailError(msg)
      toast.error(msg)
    } finally {
      if (seq === detailSeqRef.current) {
        setDetailLoading(false)
      }
    }
  }

  const openDetail = (task: UnifiedTaskItem) => {
    setDetailTarget({ kind: task.kind, id: task.id })
    const defaultMode = task.category === 'retry' || task.category === 'fail' ? 'failed' : 'all'
    setDetailMode(defaultMode)
    setDetailPage(1)
    setDetailData(null)
    setDetailError(null)
    void loadDetail(task.kind, task.id, 1, defaultMode)
  }

  const handleRetryGroup = async (groupId: string) => {
    if (retryingIds.has(groupId)) return
    setRetryingIds((prev) => {
      const next = new Set(prev)
      next.add(groupId)
      return next
    })
    try {
      const res = await api.retryGroup(groupId)
      if (res.ok) toast.success(res.message || '已触发立即重试')
      else toast.error(res.message || '触发重试失败')
      void fetchQueue()
      if (detailTarget?.id === groupId) {
        void loadDetail('group', groupId, detailPage, detailMode)
      }
    } catch (err: any) {
      toast.error(err?.message || '触发重试失败')
    } finally {
      setRetryingIds((prev) => {
        const next = new Set(prev)
        next.delete(groupId)
        return next
      })
    }
  }

  const requestDeleteGroup = (groupId: string, title?: string) => {
    const rawTarget = (title || '').trim() || groupId
    const safeTitle = privacyMode ? maskResourceName(rawTarget) : rawTarget
    setConfirmState({
      title: '删除任务组记录',
      description: '仅从本地队列移除该任务组记录，不会影响 115 网盘中已下载的文件。',
      targetLabel: safeTitle,
      confirmLabel: '确认删除记录',
      tone: 'danger',
      run: async () => {
        await api.deleteGroup(groupId)
        toast.success('已删除任务记录')
        setSelectedGroups((prev) => {
          const next = new Set(prev)
          next.delete(groupId)
          return next
        })
        if (detailTarget?.id === groupId) {
          closeDetail()
        }
        await fetchQueue()
      },
    })
  }

  const requestBatchRetry = () => {
    const ids = Array.from(selectedGroups)
    if (ids.length === 0) return
    setConfirmState({
      title: `批量立即重试 (${ids.length} 组)`,
      description: '将对所选任务组中的未完成链接立即重新投递至 115 云端离线下载。',
      confirmLabel: '立即重试已选',
      tone: 'info',
      run: async () => {
        setBatchBusy(true)
        try {
          const res = await api.batchRetryGroups(ids)
          if (res.rate_limited) {
            toast.warning(res.error || `115 接口限流：已重试 ${res.retried} 组，剩余请稍后再试`)
          } else if (res.failed > 0) {
            toast.info(`批量重试完成：触发 ${res.retried} 组，跳过/失败 ${res.failed} 组`)
          } else {
            toast.success(`已为 ${res.retried} 个任务组触发立即重试`)
          }
          setSelectedGroups(new Set())
          await fetchQueue()
        } finally {
          setBatchBusy(false)
        }
      },
    })
  }

  const requestBatchDelete = () => {
    const ids = Array.from(selectedGroups)
    if (ids.length === 0) return
    setConfirmState({
      title: `批量删除任务记录 (${ids.length} 组)`,
      description: '将从本地数据库移除选中的任务组记录，不影响 115 网盘中的实际文件。',
      confirmLabel: '确认批量删除',
      tone: 'danger',
      run: async () => {
        setBatchBusy(true)
        try {
          const res = await api.batchDeleteGroups(ids)
          toast.success(`已批量删除 ${res.deleted} 条任务组记录`)
          setSelectedGroups(new Set())
          await fetchQueue()
        } finally {
          setBatchBusy(false)
        }
      },
    })
  }

  const requestClearCategory = (cat: 'done' | 'fail') => {
    const label = cat === 'done' ? '已完成' : '已失败'
    setConfirmState({
      title: `清空全部「${label}」记录`,
      description: `将移除本地任务队列中所有「${label}」状态的批次记录，不影响 115 网盘文件。`,
      confirmLabel: `确认清空${label}`,
      tone: 'danger',
      run: async () => {
        const res = await api.clearGroups(cat)
        toast.success(`已清空 ${res.removed} 条${label}记录`)
        setSelectedGroups(new Set())
        await fetchQueue()
      },
    })
  }

  const runConfirm = async () => {
    if (!confirmState) return
    setConfirmBusy(true)
    try {
      await confirmState.run()
      setConfirmState(null)
    } catch (err: any) {
      toast.error(err?.message || '操作执行失败')
    } finally {
      setConfirmBusy(false)
    }
  }

  const batchControlsSlot = (
    <div className="flex flex-wrap items-center gap-2">
      {batchMode && selectableGroupIds.length > 0 && (
        <button
          type="button"
          onClick={toggleSelectAllPage}
          disabled={batchBusy}
          className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs inline-flex items-center gap-1.5"
        >
          {allPageSelected ? (
            <CheckSquare className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
          ) : (
            <Square className="w-3.5 h-3.5" style={{ color: 'var(--text-muted)' }} />
          )}
          <span>{allPageSelected ? '取消全选本页' : '全选本页'}</span>
        </button>
      )}
      {batchMode && selectedCount > 0 ? (
        <>
          <span className="font-semibold tabular-nums" style={{ color: 'var(--accent-ink)' }}>
            已选 {selectedCount} 组
          </span>
          <button
            type="button"
            disabled={batchBusy}
            onClick={requestBatchRetry}
            className="em-btn-primary h-7 px-3 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-50"
          >
            <RotateCcw className="w-3 h-3" />
            批量重试
          </button>
          <button
            type="button"
            disabled={batchBusy}
            onClick={requestBatchDelete}
            className="h-7 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1 active:scale-[0.97] transition-transform disabled:opacity-50"
            style={{ backgroundColor: 'var(--danger-solid, var(--danger))', color: 'var(--danger-solid-fg, #FFFFFF)' }}
          >
            <Trash2 className="w-3 h-3" />
            批量删除
          </button>
        </>
      ) : (
        <span className="tabular-nums" style={{ color: 'var(--text-secondary)' }}>
          当前筛选共 {visibleTasks.length} 条 · 第 {safePage} / {totalPages} 页
        </span>
      )}
    </div>
  )

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.16, ease: [0.23, 1, 0.32, 1] }}
      className="space-y-4"
    >
      {/* Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="text-lg sm:text-xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
              统一任务队列
            </h1>
            {sseStatus === 'connected' ? (
              <span
                className="inline-flex items-center gap-1.5 text-xs font-medium px-2.5 py-0.5 rounded-full"
                style={{
                  backgroundColor: 'var(--success-soft)',
                  color: 'var(--success)',
                  border: '1px solid var(--success-border)',
                }}
              >
                <Radio className="w-3 h-3" />
                SSE 实时同步
              </span>
            ) : sseStatus === 'disconnected' ? (
              <div className="inline-flex items-center gap-1.5">
                <span
                  role="status"
                  className="inline-flex items-center gap-1 text-xs font-medium px-2.5 py-0.5 rounded-full"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    color: 'var(--danger)',
                    border: '1px solid var(--danger-border)',
                  }}
                >
                  <WifiOff className="w-3 h-3 shrink-0" />
                  SSE 连接已断开
                </span>
                <button
                  type="button"
                  onClick={() => setSseNonce((n) => n + 1)}
                  className="em-btn-secondary h-7 px-2.5 rounded-full text-xs inline-flex items-center gap-1"
                >
                  <RefreshCw className="w-3 h-3" style={{ color: 'var(--accent)' }} />
                  重新连接
                </button>
              </div>
            ) : (
              <span
                className="inline-flex items-center gap-1.5 text-xs font-medium px-2.5 py-0.5 rounded-full"
                style={{
                  backgroundColor: 'var(--warning-soft)',
                  color: 'var(--warning)',
                  border: '1px solid var(--warning-border)',
                }}
              >
                <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" />
                正在建立 SSE…
              </span>
            )}
          </div>
          <p className="text-xs mt-0.5" style={{ color: 'var(--text-secondary)' }}>
            自动重试：
            {queueData?.auto_retry_enabled
              ? `已开启（上限 ${queueData.retry_max_wait_label}）`
              : '已关闭（可点击单行重试或展开逐条磁力明细抽屉）'}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {(filter === 'done' || filter === 'fail') && (counts[filter] ?? 0) > 0 && (
            <button
              type="button"
              onClick={() => requestClearCategory(filter)}
              className="em-btn-danger h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
            >
              <Trash2 className="w-3.5 h-3.5 shrink-0" />
              清空{filter === 'done' ? '已完成' : '已失败'}
            </button>
          )}
          <button
            type="button"
            onClick={() => {
              setBatchMode((v) => {
                if (v) setSelectedGroups(new Set())
                return !v
              })
            }}
            className="h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 transition-[background-color,border-color,transform] active:scale-[0.97]"
            style={{
              backgroundColor: batchMode ? 'var(--accent-soft)' : 'var(--bg-surface)',
              color: batchMode ? 'var(--accent-ink)' : 'var(--text-primary)',
              border: `1px solid ${batchMode ? 'var(--accent)' : 'var(--border-control)'}`,
            }}
          >
            <ListChecks className="w-3.5 h-3.5 shrink-0" />
            {batchMode ? '退出批量' : '批量管理'}
          </button>
          <button
            type="button"
            onClick={() => void fetchQueue()}
            disabled={loading}
            className="em-btn-secondary h-8 min-w-[82px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
          >
            <RefreshCw
              data-loading-spinner={loading ? 'true' : undefined}
              className={`w-3.5 h-3.5 shrink-0 ${loading ? 'animate-spin' : ''}`}
              style={{ color: 'var(--accent)' }}
            />
            <span>{loading ? '刷新中…' : '刷新'}</span>
          </button>
        </div>
      </div>

      {/* Status Filter + Debounced 200ms Local Search */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="overflow-x-auto pb-0.5 no-scrollbar">
          <SegmentedControl<TaskFilter>
            ariaLabel="按任务状态筛选"
            value={filter}
            size="sm"
            onChange={handleFilterChange}
            options={[
              { value: 'all', label: '全部', badge: counts.all ?? 0 },
              { value: 'run', label: '进行中', badge: counts.run ?? 0 },
              { value: 'retry', label: '待重试', badge: counts.retry ?? 0 },
              { value: 'done', label: '已完成', badge: counts.done ?? 0 },
              { value: 'fail', label: '已失败', badge: counts.fail ?? 0 },
            ]}
          />
        </div>

        <div className="flex items-center gap-2 w-full sm:w-auto shrink-0">
          <div className="relative flex-1 sm:flex-none sm:w-64">
            <Search
              className="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
              style={{ color: 'var(--text-muted)' }}
            />
            <input
              type="text"
              aria-label="按关键词筛选任务队列"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
              placeholder="按任务名称、ID 或阶段筛选…"
              className="em-input h-8 pl-8 pr-8 text-base sm:text-xs"
            />
            {searchInput && (
              <button
                type="button"
                onClick={() => setSearchInput('')}
                aria-label="清空搜索关键词"
                className="em-btn-ghost absolute right-1 top-1/2 -translate-y-1/2 w-6 h-6 rounded-md inline-flex items-center justify-center"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
          {isColsCustomized && (
            <button
              type="button"
              onClick={() => {
                resetAllColWidths()
                toast.success('已恢复任务队列表格默认列宽')
              }}
              className="em-btn-secondary hidden lg:inline-flex h-8 px-2.5 rounded-lg text-xs items-center gap-1.5 whitespace-nowrap shrink-0"
              title="将桌面表格各列恢复为默认宽度"
            >
              <Columns3 className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
              <span>重置列宽</span>
            </button>
          )}
        </div>
      </div>

      {/* Top Pagination + On-Demand Batch Strip */}
      {visibleTasks.length > 0 && (
        <PaginationBar
          position="top"
          page={safePage}
          totalPages={totalPages}
          totalCount={visibleTasks.length}
          loading={loading}
          onPageChange={setPage}
          leftSlot={batchControlsSlot}
        />
      )}

      {/* High-Density Row-Table Container */}
      <section className="em-table-shell rounded-xl">
        {loading && !queueData ? (
          <TasksTableSkeleton />
        ) : !queueData && loadError ? (
          <div role="alert" className="p-8 text-center space-y-3">
            <div
              className="w-10 h-10 rounded-xl mx-auto flex items-center justify-center"
              style={{ backgroundColor: 'var(--danger-soft)', color: 'var(--danger)' }}
            >
              <AlertTriangle className="w-5 h-5" />
            </div>
            <div className="space-y-1">
              <div className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                任务队列加载失败
              </div>
              <div className="text-xs" style={{ color: 'var(--danger)' }}>
                {privacyMode ? maskText(loadError) : loadError}
              </div>
            </div>
            <button
              type="button"
              onClick={() => void fetchQueue()}
              className="em-btn-primary h-9 px-4 rounded-xl text-xs inline-flex items-center gap-1.5"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              立即重试
            </button>
          </div>
        ) : visibleTasks.length === 0 ? (
          <div className="py-12 px-4 text-center space-y-2">
            <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {debouncedQuery
                ? `未找到包含「${searchInput.trim()}」的任务记录`
                : '当前筛选条件下暂无任务记录'}
            </div>
            {debouncedQuery && (
              <button
                type="button"
                onClick={() => setSearchInput('')}
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs"
              >
                清空搜索条件
              </button>
            )}
          </div>
        ) : (
          <>
            {/* Desktop High-Density Table (>=1024px lg, resizable columns persisted to localStorage) */}
            <div className="hidden lg:block overflow-x-auto">
              <table
                className="w-full border-collapse text-xs table-fixed"
                style={{ minWidth: `${tasksMinTableWidth}px` }}
              >
                <colgroup>
                  {batchMode && <col style={{ width: `${BATCH_SELECT_COL_WIDTH}px` }} />}
                  {TASKS_COLUMNS.map((col) => (
                    <col
                      key={col.key}
                      style={
                        colWidths[col.key] !== undefined
                          ? { width: `${colWidths[col.key]}px` }
                          : undefined
                      }
                    />
                  ))}
                  <col
                    style={
                      hasFlexOverride ? undefined : { width: `${TASKS_ACTION_COL_WIDTH}px` }
                    }
                  />
                </colgroup>
                <thead>
                  <tr>
                    {batchMode && <th className="em-th text-center">选</th>}
                    {TASKS_COLUMNS.map((col) => {
                      const alignRight = col.key === 'ratio' || col.key === 'created'
                      return (
                        <th
                          key={col.key}
                          className={`em-th em-th-resizable ${alignRight ? 'text-right' : ''}`}
                        >
                          <span className="block truncate">{col.label}</span>
                          <ColumnResizeHandle
                            label={col.label}
                            currentWidth={colWidths[col.key]}
                            minWidth={col.minWidth}
                            maxWidth={col.maxWidth}
                            isResizing={resizingCol === col.key}
                            onPointerDown={(e) => startResize(col.key, e)}
                            onDoubleClick={() => resetColumn(col.key)}
                            onKeyDown={(e) => handleKeyResize(col.key, e)}
                          />
                        </th>
                      )
                    })}
                    <th className="em-th text-right">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {pageTasks.map((t) => {
                    const meta = getCategoryMeta(t.category)
                    const pct = t.total > 0 ? Math.round((t.success / t.total) * 100) : 0
                    const isSelectable = batchMode && t.kind === 'group'
                    const isSelected = isSelectable && selectedGroups.has(t.id)
                    const canRetry = t.kind === 'group' && (t.category === 'retry' || t.category === 'fail')
                    const isRowRetrying = retryingIds.has(t.id)

                    return (
                      <tr
                        key={`${t.kind}-${t.id}`}
                        onClick={() => openDetail(t)}
                        className={`em-row ${meta.rowClass} ${isSelected ? 'em-row-selected' : ''} cursor-pointer`}
                      >
                        {batchMode && (
                          <td className="em-td text-center" onClick={(e) => e.stopPropagation()}>
                            {isSelectable ? (
                              <button
                                type="button"
                                role="checkbox"
                                aria-checked={isSelected}
                                onClick={() => toggleGroupSelect(t.id)}
                                className="p-1 rounded"
                                aria-label={`选择任务组 ${privacyMode ? maskResourceName(t.title || t.id) : (t.title || t.id)}`}
                              >
                                {isSelected ? (
                                  <CheckSquare className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                                ) : (
                                  <Square className="w-4 h-4" style={{ color: 'var(--text-muted)' }} />
                                )}
                              </button>
                            ) : (
                              <span style={{ color: 'var(--text-muted)' }}>—</span>
                            )}
                          </td>
                        )}
                        <td className="em-td whitespace-nowrap">
                          <span
                            className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium"
                            style={{
                              backgroundColor: meta.bg,
                              color: meta.fg,
                              border: `1px solid ${meta.border}`,
                            }}
                          >
                            {meta.label}
                          </span>
                        </td>
                        <td className="em-td overflow-hidden">
                          <div
                            className="font-semibold truncate"
                            style={{ color: 'var(--text-primary)' }}
                            title={privacyMode ? maskResourceName(t.title || t.id) : (t.title || t.id)}
                          >
                            {privacyMode ? maskResourceName(t.title || t.id) : (t.title || t.id)}
                          </div>
                          {t.stage && t.kind === 'live' && (
                            <div className="text-xs truncate mt-0.5" style={{ color: 'var(--info)' }}>
                              {t.stage}
                            </div>
                          )}
                        </td>
                        <td className="em-td whitespace-nowrap">
                          <div className="flex items-center gap-2">
                            <div
                              className="flex-1 h-1.5 rounded-full overflow-hidden"
                              style={{ backgroundColor: 'var(--bg-subtle)' }}
                            >
                              <div
                                className="h-full rounded-full transition-[width] duration-300"
                                style={{
                                  width: `${Math.max(pct, t.category === 'run' ? 8 : 0)}%`,
                                  backgroundColor: meta.bar,
                                }}
                              />
                            </div>
                            <span className="font-mono text-xs font-semibold tabular-nums w-9 text-right" style={{ color: 'var(--text-primary)' }}>
                              {pct}%
                            </span>
                          </div>
                        </td>
                        <td className="em-td text-right font-mono tabular-nums whitespace-nowrap">
                          <strong style={{ color: 'var(--text-primary)' }}>{t.success}</strong>
                          <span style={{ color: 'var(--text-muted)' }}> / {t.total}</span>
                        </td>
                        <td className="em-td whitespace-nowrap tabular-nums overflow-hidden">
                          <div className="text-xs truncate" style={{ color: 'var(--text-secondary)' }}>
                            第 {t.attempt} 次尝试
                          </div>
                          {t.next_retry_text && (
                            <div className="text-xs truncate" style={{ color: 'var(--warning)' }}>
                              下次：{t.next_retry_text}
                            </div>
                          )}
                        </td>
                        <td className="em-td text-right font-mono text-xs tabular-nums whitespace-nowrap" style={{ color: 'var(--text-muted)' }}>
                          {t.created_text}
                        </td>
                        {/* Fixed 3-slot action column guarantees zero horizontal button shift */}
                        <td className="em-td text-right whitespace-nowrap" onClick={(e) => e.stopPropagation()}>
                          <div className="inline-flex items-center justify-end gap-1.5">
                            <button
                              type="button"
                              onClick={() => openDetail(t)}
                              className="em-btn-secondary h-7 w-[64px] rounded-md text-xs inline-flex items-center justify-center gap-1 shrink-0"
                              title="展开明细抽屉"
                            >
                              <Eye className="w-3 h-3 shrink-0" style={{ color: 'var(--accent)' }} />
                              <span>明细</span>
                            </button>
                            {canRetry ? (
                              <button
                                type="button"
                                disabled={isRowRetrying}
                                onClick={() => void handleRetryGroup(t.id)}
                                className="em-btn-secondary h-7 w-7 rounded-md inline-flex items-center justify-center shrink-0 disabled:opacity-50"
                                title="立即重试"
                                aria-label={`重试 ${privacyMode ? maskResourceName(t.title || t.id) : (t.title || t.id)}`}
                              >
                                {isRowRetrying ? (
                                  <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" style={{ color: 'var(--accent)' }} />
                                ) : (
                                  <RotateCcw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                                )}
                              </button>
                            ) : (
                              <span className="w-7 h-7 inline-block shrink-0" aria-hidden="true" />
                            )}
                            {t.kind === 'group' ? (
                              <button
                                type="button"
                                onClick={() => requestDeleteGroup(t.id, t.title)}
                                className="em-btn-danger h-7 w-7 rounded-md inline-flex items-center justify-center shrink-0"
                                title="删除记录"
                                aria-label={`删除 ${privacyMode ? maskResourceName(t.title || t.id) : (t.title || t.id)}`}
                              >
                                <Trash2 className="w-3.5 h-3.5" />
                              </button>
                            ) : (
                              <span className="w-7 h-7 inline-block shrink-0" aria-hidden="true" />
                            )}
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>

            {/* Compact & Mobile High-Density Opaque Cards (<1024px lg) */}
            <div className="lg:hidden divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
              {pageTasks.map((t) => {
                const meta = getCategoryMeta(t.category)
                const pct = t.total > 0 ? Math.round((t.success / t.total) * 100) : 0
                const isSelectable = batchMode && t.kind === 'group'
                const isSelected = isSelectable && selectedGroups.has(t.id)
                const canRetry = t.kind === 'group' && (t.category === 'retry' || t.category === 'fail')
                const isRowRetrying = retryingIds.has(t.id)
                return (
                  <div
                    key={`m-${t.kind}-${t.id}`}
                    onClick={() => openDetail(t)}
                    className={`em-row ${meta.rowClass} ${isSelected ? 'em-row-selected' : ''} p-3.5 space-y-2.5 cursor-pointer`}
                    style={{ borderColor: 'var(--border-subtle)' }}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex items-start gap-2 min-w-0 flex-1">
                        {isSelectable && (
                          <button
                            type="button"
                            role="checkbox"
                            aria-checked={isSelected}
                            onClick={(e) => {
                              e.stopPropagation()
                              toggleGroupSelect(t.id)
                            }}
                            className="relative p-1 mt-0.5 shrink-0 after:content-[''] after:absolute after:-inset-2"
                            aria-label={`选择 ${privacyMode ? maskResourceName(t.title || t.id) : (t.title || t.id)}`}
                          >
                            {isSelected ? (
                              <CheckSquare className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                            ) : (
                              <Square className="w-4 h-4" style={{ color: 'var(--text-muted)' }} />
                            )}
                          </button>
                        )}
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5">
                            <span
                              className="text-xs font-semibold px-2 py-0.5 rounded-full shrink-0"
                              style={{ backgroundColor: meta.bg, color: meta.fg, border: `1px solid ${meta.border}` }}
                            >
                              {meta.label}
                            </span>
                            <span className="text-xs font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                              {privacyMode ? maskResourceName(t.title || t.id) : (t.title || t.id)}
                            </span>
                          </div>
                          <div className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                            <span>{t.success}/{t.total}</span>
                            <span>第 {t.attempt} 次</span>
                            <span className="font-mono" style={{ color: 'var(--text-muted)' }}>{t.created_text}</span>
                          </div>
                        </div>
                      </div>
                      <span className="text-xs font-mono font-bold tabular-nums shrink-0" style={{ color: 'var(--text-primary)' }}>
                        {pct}%
                      </span>
                    </div>
                    <div className="w-full h-1.5 rounded-full overflow-hidden" style={{ backgroundColor: 'var(--bg-subtle)' }}>
                      <div
                        className="h-full rounded-full"
                        style={{
                          width: `${Math.max(pct, t.category === 'run' ? 8 : 0)}%`,
                          backgroundColor: meta.bar,
                        }}
                      />
                    </div>
                    <div className="flex items-center justify-end gap-2 pt-0.5" onClick={(e) => e.stopPropagation()}>
                      {canRetry && (
                        <button
                          type="button"
                          disabled={isRowRetrying}
                          onClick={() => void handleRetryGroup(t.id)}
                          className="em-btn-secondary min-h-[36px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-50"
                        >
                          {isRowRetrying ? (
                            <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" style={{ color: 'var(--accent)' }} />
                          ) : (
                            <RotateCcw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                          )}
                          <span>{isRowRetrying ? '重试中…' : '立即重试'}</span>
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => openDetail(t)}
                        className="em-btn-secondary min-h-[36px] px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                      >
                        <Eye className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                        <span>查看明细</span>
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>
          </>
        )}
      </section>

      {/* Bottom Pagination */}
      {visibleTasks.length > 0 && (totalPages > 1 || selectedCount > 0) && (
        <PaginationBar
          position="bottom"
          page={safePage}
          totalPages={totalPages}
          totalCount={visibleTasks.length}
          loading={loading}
          onPageChange={setPage}
          leftSlot={selectedCount > 0 ? batchControlsSlot : undefined}
        />
      )}

      {/* Right Slide-Over Magnet Detail Drawer (Esc Capture + Scroll Lock + WebKit Backdrop + dvh fallback) */}
      {detailTarget &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={drawerRef}
            tabIndex={-1}
            className="fixed inset-0 z-[65] flex justify-end items-end sm:items-stretch outline-none"
            style={{
              backgroundColor: 'rgba(6, 12, 10, 0.56)',
              backdropFilter: 'blur(3px)',
              WebkitBackdropFilter: 'blur(3px)',
            }}
            onMouseDown={(e) => {
              if (e.target === e.currentTarget) {
                closeDetail()
              }
            }}
            role="dialog"
            aria-modal="true"
            aria-label="任务组逐条磁力明细抽屉"
          >
            <motion.div
              initial={{ opacity: 0, x: 20 }}
              animate={{ opacity: 1, x: 0 }}
              transition={{ duration: 0.2, ease: [0.32, 0.72, 0, 1] }}
              className="em-drawer-sheet w-full sm:max-w-[620px] rounded-t-2xl sm:rounded-none flex flex-col overflow-hidden"
              style={{
                backgroundColor: 'var(--bg-elevated)',
                borderLeft: '1px solid var(--border-strong)',
                borderTop: '1px solid var(--border-strong)',
              }}
            >
              {/* Drawer Header */}
              <div
                className="px-5 py-3.5 flex items-center justify-between gap-3 shrink-0"
                style={{ borderBottom: '1px solid var(--border-subtle)', backgroundColor: 'var(--bg-surface)' }}
              >
                <div className="min-w-0">
                  <h2 className="text-sm sm:text-base font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                    {detailData?.display_name || detailData?.title
                      ? privacyMode
                        ? maskResourceName(detailData.display_name || detailData.title)
                        : detailData.display_name || detailData.title
                      : '任务组明细'}
                  </h2>
                  {detailData?.save_path && (
                    <p className="text-xs font-mono truncate mt-0.5" style={{ color: 'var(--text-muted)' }}>
                      {privacyMode ? maskPath(detailData.save_path) : detailData.save_path}
                    </p>
                  )}
                </div>
                <button
                  type="button"
                  onClick={closeDetail}
                  aria-label="关闭明细抽屉"
                  className="em-btn-ghost w-9 h-9 rounded-xl inline-flex items-center justify-center shrink-0"
                >
                  <X className="w-4 h-4" />
                </button>
              </div>

              {/* Drawer Body */}
              <div className="p-4 sm:p-5 overflow-y-auto flex-1 space-y-3.5">
                {detailLoading && !detailData ? (
                  <DrawerSkeleton />
                ) : !detailData && detailError ? (
                  <div role="alert" className="py-10 text-center space-y-3">
                    <div className="text-xs font-medium" style={{ color: 'var(--danger)' }}>
                      {privacyMode ? maskText(detailError) : detailError}
                    </div>
                    <button
                      type="button"
                      onClick={() => void loadDetail(detailTarget.kind, detailTarget.id, detailPage, detailMode)}
                      className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
                    >
                      <RefreshCw className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                      重新加载明细
                    </button>
                  </div>
                ) : detailData ? (
                  <>
                    {detailData.kind === 'group' && (
                      <div
                        className="rounded-xl p-3 flex flex-wrap items-center justify-between gap-2.5 text-xs"
                        style={{
                          backgroundColor: 'var(--bg-subtle)',
                          border: '1px solid var(--border-subtle)',
                        }}
                      >
                        <div className="space-y-0.5 tabular-nums">
                          <div>
                            成功 <strong style={{ color: 'var(--success)' }}>{detailData.summary.success}</strong> · 待重试{' '}
                            <strong style={{ color: 'var(--warning)' }}>{detailData.summary.failed}</strong> · 已失败{' '}
                            <strong style={{ color: 'var(--danger)' }}>{detailData.summary.dead}</strong> · 共{' '}
                            <strong>{detailData.summary.total}</strong>
                          </div>
                          <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
                            第 {detailData.attempt} 次尝试
                            {detailData.next_retry_text ? ` · ${detailData.next_retry_text}` : ''}
                          </div>
                        </div>

                        <div className="flex flex-wrap items-center gap-1.5">
                          <button
                            type="button"
                            disabled={detailLoading}
                            onClick={() => {
                              const nextMode = detailMode === 'failed' ? 'all' : 'failed'
                              setDetailMode(nextMode)
                              setDetailPage(1)
                              void loadDetail('group', detailTarget.id, 1, nextMode)
                            }}
                            className="em-btn-secondary h-8 min-w-[92px] px-2.5 rounded-lg text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-55"
                          >
                            {detailLoading && (
                              <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin shrink-0" />
                            )}
                            <span>{detailMode === 'failed' ? '显示全部' : '只看未完成'}</span>
                          </button>
                          {(detailData.summary.failed > 0 || detailData.summary.dead > 0) && (
                            <button
                              type="button"
                              onClick={() => void handleRetryGroup(detailData.group_id)}
                              disabled={retryingIds.has(detailData.group_id)}
                              className="em-btn-primary h-8 min-w-[92px] px-2.5 rounded-lg text-xs inline-flex items-center justify-center gap-1 disabled:opacity-55"
                            >
                              {retryingIds.has(detailData.group_id) ? (
                                <>
                                  <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" />
                                  <span>重试中…</span>
                                </>
                              ) : (
                                <>
                                  <RotateCcw className="w-3 h-3" />
                                  <span>立即重试</span>
                                </>
                              )}
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() =>
                              requestDeleteGroup(
                                detailData.group_id,
                                detailData.display_name || detailData.title,
                              )
                            }
                            className="em-btn-danger h-8 w-8 rounded-lg inline-flex items-center justify-center"
                            title="删除记录"
                            aria-label="删除任务记录"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>
                    )}

                    {detailData.kind === 'group' && detailData.total_pages > 1 && (
                      <PaginationBar
                        position="inline"
                        page={detailData.page}
                        totalPages={detailData.total_pages}
                        loading={detailLoading}
                        onPageChange={(p) => {
                          setDetailPage(p)
                          void loadDetail('group', detailTarget.id, p, detailMode)
                        }}
                      />
                    )}

                    <div
                      className={`em-table-shell rounded-xl transition-opacity duration-150 ${
                        detailLoading ? 'opacity-60' : 'opacity-100'
                      }`}
                    >
                      <div className="divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
                        {(detailData.items || []).map((it) => {
                          const rowCls =
                            it.status === 'success'
                              ? 'em-row-success'
                              : it.status === 'failed' || it.status === 'dead'
                              ? 'em-row-danger'
                              : 'em-row-info'
                          return (
                            <div
                              key={it.index}
                              className={`em-row ${rowCls} px-3.5 py-2.5 flex items-start justify-between gap-3 text-xs`}
                              style={{ borderColor: 'var(--border-subtle)' }}
                            >
                              <div className="min-w-0 flex-1">
                                <div className="flex items-start gap-2">
                                  {it.status === 'success' ? (
                                    <CheckCircle2 className="w-3.5 h-3.5 shrink-0 mt-0.5" style={{ color: 'var(--success)' }} />
                                  ) : it.status === 'failed' || it.status === 'dead' ? (
                                    <AlertCircle className="w-3.5 h-3.5 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
                                  ) : (
                                    <Clock className="w-3.5 h-3.5 shrink-0 mt-0.5" style={{ color: 'var(--info)' }} />
                                  )}
                                  <span className="font-medium break-all" style={{ color: 'var(--text-primary)' }}>
                                    {privacyMode ? maskResourceName(it.name) : it.name}
                                  </span>
                                </div>
                                {(it.magnet || it.link) && (
                                  <div className="text-xs font-mono truncate mt-0.5 pl-5.5" style={{ color: 'var(--text-muted)' }}>
                                    {privacyMode ? maskLink(it.magnet || it.link) : it.magnet || it.link}
                                  </div>
                                )}
                              </div>
                              <span className="shrink-0 font-mono text-xs tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                                {detailData.kind === 'live' ? `${it.percent ?? 0}%` : `第 ${it.attempt ?? 1} 次`}
                              </span>
                            </div>
                          )
                        })}
                      </div>
                    </div>

                    {detailData.kind === 'group' && detailData.total_pages > 1 && (
                      <PaginationBar
                        position="inline"
                        page={detailData.page}
                        totalPages={detailData.total_pages}
                        loading={detailLoading}
                        onPageChange={(p) => {
                          setDetailPage(p)
                          void loadDetail('group', detailTarget.id, p, detailMode)
                        }}
                      />
                    )}
                  </>
                ) : null}
              </div>
            </motion.div>
          </div>,
          document.body,
        )}

      <DangerConfirmModal
        open={Boolean(confirmState)}
        title={confirmState?.title || ''}
        description={confirmState?.description || ''}
        targetLabel={confirmState?.targetLabel}
        confirmLabel={confirmState?.confirmLabel || '确认'}
        tone={confirmState?.tone || 'danger'}
        loading={confirmBusy}
        onConfirm={runConfirm}
        onCancel={() => setConfirmState(null)}
      />
    </motion.div>
  )
}
