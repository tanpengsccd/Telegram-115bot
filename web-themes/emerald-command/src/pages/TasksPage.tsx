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
  getClientCacheEpoch,
  getCurrentAccountScope,
  isKnownAccountScope,
  setCachedTasks,
  subscribeClientCacheEpoch,
  verifySessionAfterAuthExpired,
  type TaskDetailResponse,
  type TasksListResponse,
  type UnifiedTaskItem,
} from '@shared/api/client'
import type { TaskFilter } from '@shared/hooks/useUrlRouter'
import { SegmentedControl } from '@shared/components/SegmentedControl'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { OVERLAY_PRIORITY, useOverlayLayer } from '@shared/hooks/useOverlayLayer'
import {
  getPrivacySafeErrorMessage,
  maskLink,
  maskPath,
  maskResourceName,
  toastPrivacyError,
  toastPrivacyMessage,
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
  rawTarget?: string
  consequences?: string[]
  confirmLabel: string
  tone: 'danger' | 'warning' | 'info'
  run: () => Promise<void>
}

function makeCountsSignature(res: TasksListResponse | null | undefined): string {
  if (!res) return ''
  const c = res.counts || { all: 0, run: 0, retry: 0, done: 0, fail: 0 }
  const pc = res.persisted_counts
  const ic = res.item_counts
  return [
    c.all ?? 0,
    c.run ?? 0,
    c.retry ?? 0,
    c.done ?? 0,
    c.fail ?? 0,
    pc?.done ?? '',
    pc?.fail ?? '',
    ic?.failed_items ?? '',
    ic?.due_retry_items ?? '',
  ].join(':')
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
  const rawInitialCache = isKnownAccountScope(getCurrentAccountScope()) ? getCachedTasks() : null
  const canHydrateInitial = Boolean(
    rawInitialCache &&
      (!initialFilter || initialFilter === 'all') &&
      (!rawInitialCache.filter || rawInitialCache.filter === 'all') &&
      (!rawInitialCache.page || rawInitialCache.page === 1) &&
      !rawInitialCache.query,
  )
  const initialCache: TasksListResponse | null =
    canHydrateInitial && rawInitialCache
      ? {
          ...rawInitialCache,
          filter: 'all',
          query: '',
          page: 1,
          page_size: LIST_PAGE_SIZE,
          total_matched:
            rawInitialCache.total_matched ??
            rawInitialCache.counts?.all ??
            (rawInitialCache.tasks || []).length,
          total_pages: Math.max(
            1,
            Math.ceil(
              (rawInitialCache.total_matched ??
                rawInitialCache.counts?.all ??
                (rawInitialCache.tasks || []).length) / LIST_PAGE_SIZE,
            ),
          ),
          tasks: (rawInitialCache.tasks || []).slice(0, LIST_PAGE_SIZE),
        }
      : null

  const [filter, setFilter] = useState<TaskFilter>(initialFilter || 'all')
  const [searchInput, setSearchInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')
  const [page, setPage] = useState(1)
  const [queueData, setQueueData] = useState<TasksListResponse | null>(initialCache)
  const [loading, setLoading] = useState(!initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [sseStatus, setSseStatus] = useState<'connecting' | 'connected' | 'disconnected'>('connecting')
  const [sseNonce, setSseNonce] = useState(0)
  const [clearPreviewLoading, setClearPreviewLoading] = useState(false)

  // Version/view/sequence guards prevent stale REST response or SSE push from clobbering active page/filter/search
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])
  const defaultViewSseVersionRef = useRef(0)
  const queueSeqRef = useRef(0)
  const knownEpochRef = useRef(getClientCacheEpoch())
  const knownScopeRef = useRef(getCurrentAccountScope())
  const lastCountsKeyRef = useRef(makeCountsSignature(initialCache))
  const silentRefreshTimerRef = useRef<number | null>(null)
  const viewRef = useRef({
    filter,
    page,
    query: debouncedQuery,
    privacyMode,
  })
  viewRef.current = { filter, page, query: debouncedQuery, privacyMode }

  // On-demand batch mode (OFF by default for clean browsing)
  const [batchMode, setBatchMode] = useState(false)
  const [selectedGroups, setSelectedGroups] = useState<Set<string>>(new Set())
  const [batchBusy, setBatchBusy] = useState(false)

  // Slide-over magnet detail drawer with sequence + session anti-stale guards
  const [detailTarget, setDetailTarget] = useState<{ kind: string; id: string } | null>(null)
  const [detailData, setDetailData] = useState<TaskDetailResponse | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)
  const [detailMode, setDetailMode] = useState<'all' | 'failed'>('all')
  const [detailPage, setDetailPage] = useState(1)
  const [detailLoading, setDetailLoading] = useState(false)
  const detailSeqRef = useRef(0)
  const detailSessionRef = useRef(0)
  const detailTargetRef = useRef<{ kind: string; id: string } | null>(null)
  detailTargetRef.current = detailTarget
  const detailPageRef = useRef(detailPage)
  detailPageRef.current = detailPage
  const detailModeRef = useRef(detailMode)
  detailModeRef.current = detailMode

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
    setFilter((prev) => {
      if (prev !== resolved) {
        setPage(1)
        setSelectedGroups(new Set())
      }
      return resolved
    })
  }, [initialFilter])

  // Debounce server-side search input (250ms)
  useEffect(() => {
    if (privacyMode) {
      setDebouncedQuery('')
      return
    }
    const nextQuery = searchInput.trim()
    const t = window.setTimeout(() => {
      setDebouncedQuery((prev) => {
        if (prev !== nextQuery) {
          setPage(1)
          setSelectedGroups(new Set())
        }
        return nextQuery
      })
    }, 250)
    return () => window.clearTimeout(t)
  }, [searchInput, privacyMode])

  // Clear search input & debounced query immediately on entering privacy mode (anti-side-channel)
  useEffect(() => {
    if (privacyMode) {
      setSearchInput('')
      setDebouncedQuery((prev) => {
        if (prev !== '') {
          setPage(1)
          setSelectedGroups(new Set())
        }
        return ''
      })
    }
  }, [privacyMode])

  const fetchQueue = async (opts?: {
    filter?: TaskFilter
    page?: number
    query?: string
    silent?: boolean
  }) => {
    const targetFilter = opts?.filter ?? viewRef.current.filter
    const targetPage = Math.max(1, opts?.page ?? viewRef.current.page)
    const targetQuery = viewRef.current.privacyMode
      ? ''
      : (opts?.query ?? viewRef.current.query).trim()
    const isDefaultView = targetFilter === 'all' && targetPage === 1 && !targetQuery
    const seq = ++queueSeqRef.current
    const startDefaultSseVersion = defaultViewSseVersionRef.current
    const startEpoch = getClientCacheEpoch()
    const startScope = getCurrentAccountScope()
    knownEpochRef.current = startEpoch
    knownScopeRef.current = startScope
    if (!opts?.silent) {
      setLoading(true)
      setLoadError(null)
    }
    try {
      const res = await api.listTasks(targetFilter, {
        page: targetPage,
        pageSize: LIST_PAGE_SIZE,
        q: targetQuery || undefined,
      })
      if (
        !mountedRef.current ||
        seq !== queueSeqRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      // On default view only, discard older REST payload if a newer SSE push arrived mid-flight
      if (isDefaultView && defaultViewSseVersionRef.current > startDefaultSseVersion) {
        return
      }
      const totalMatched =
        res.total_matched ??
        (targetQuery ? (res.tasks || []).length : res.counts?.[targetFilter] ?? (res.tasks || []).length)
      const totalPages = Math.max(1, res.total_pages ?? Math.ceil(totalMatched / LIST_PAGE_SIZE))
      const resolvedPage = Math.min(Math.max(1, res.page ?? targetPage), totalPages)
      const normalized: TasksListResponse = {
        ...res,
        filter: res.filter || targetFilter,
        query: res.query ?? targetQuery,
        page: resolvedPage,
        page_size: res.page_size ?? LIST_PAGE_SIZE,
        total_matched: totalMatched,
        total_pages: totalPages,
      }
      lastCountsKeyRef.current = makeCountsSignature(normalized)
      if (isDefaultView && isKnownAccountScope(startScope)) {
        setCachedTasks(normalized, startEpoch)
      }
      setQueueData(normalized)
      setLoadError(null)
      if (resolvedPage !== targetPage) {
        setPage(resolvedPage)
      }
    } catch (err: any) {
      if (
        !mountedRef.current ||
        seq !== queueSeqRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      if (!opts?.silent) {
        const msg = err?.message || '加载任务队列失败'
        setLoadError(msg)
        toastPrivacyError(err, '加载任务队列失败')
      }
    } finally {
      if (mountedRef.current && seq === queueSeqRef.current && !opts?.silent) {
        setLoading(false)
      }
    }
  }

  // Server-side pagination, filter & debounced search fetch
  useEffect(() => {
    void fetchQueue({
      filter,
      page,
      query: privacyMode ? '' : debouncedQuery,
    })
  }, [filter, page, debouncedQuery, sseNonce])

  useEffect(() => {
    let cancelled = false
    const sseEpoch = getClientCacheEpoch()
    const sseScope = getCurrentAccountScope()
    setSseStatus('connecting')
    const es = new EventSource('/api/v1/events/stream', { withCredentials: true })
    es.onopen = () => {
      if (!cancelled) setSseStatus('connected')
    }
    es.onerror = () => {
      if (!cancelled) setSseStatus('disconnected')
    }
    es.addEventListener('auth_expired', () => {
      es.close()
      if (cancelled) return
      setSseStatus('disconnected')
      // P2-05: Confirm session expiration via /api/v1/auth/me before logging out
      void verifySessionAfterAuthExpired().then((result) => {
        if (cancelled) return
        if (result === 'valid') {
          setSseNonce((n) => n + 1)
        } else if (result === 'expired') {
          toast.warning('登录会话已过期，请重新登录')
        }
      })
    })
    es.addEventListener('tasks', (ev: MessageEvent) => {
      try {
        if (
          cancelled ||
          sseEpoch !== getClientCacheEpoch() ||
          sseScope !== getCurrentAccountScope()
        ) {
          return
        }
        const parsed = JSON.parse(ev.data) as TasksListResponse
        const totalAll = parsed.total_matched ?? parsed.counts?.all ?? (parsed.tasks || []).length
        const defaultPageSlice: TasksListResponse = {
          ...parsed,
          filter: 'all',
          query: '',
          page: 1,
          page_size: LIST_PAGE_SIZE,
          total_matched: totalAll,
          total_pages: Math.max(1, Math.ceil(totalAll / LIST_PAGE_SIZE)),
          tasks: (parsed.tasks || []).slice(0, LIST_PAGE_SIZE),
        }
        if (isKnownAccountScope(sseScope)) {
          setCachedTasks(defaultPageSlice, sseEpoch)
        }

        const cur = viewRef.current
        const curEffectiveQuery = cur.privacyMode ? '' : cur.query.trim()
        const isDefaultView = cur.filter === 'all' && cur.page === 1 && !curEffectiveQuery
        const nextCountsKey = makeCountsSignature(parsed)
        const prevCountsKey = lastCountsKeyRef.current
        lastCountsKeyRef.current = nextCountsKey

        if (isDefaultView) {
          defaultViewSseVersionRef.current += 1
          setQueueData(defaultPageSlice)
          setLoadError(null)
          setLoading(false)
        } else {
          // Non-default view (page >= 2, filtered, or searching): NEVER overwrite current page list or jump to page 1!
          setQueueData((prev) => {
            if (!prev) return prev
            return {
              ...prev,
              counts: parsed.counts ?? prev.counts,
              persisted_counts: parsed.persisted_counts ?? prev.persisted_counts,
              item_counts: parsed.item_counts ?? prev.item_counts,
              retry_budget: parsed.retry_budget ?? prev.retry_budget,
              auto_retry_enabled: parsed.auto_retry_enabled ?? prev.auto_retry_enabled,
              retry_max_wait_hours: parsed.retry_max_wait_hours ?? prev.retry_max_wait_hours,
              retry_max_wait_label: parsed.retry_max_wait_label ?? prev.retry_max_wait_label,
            }
          })
          if (prevCountsKey && nextCountsKey !== prevCountsKey) {
            if (silentRefreshTimerRef.current !== null) {
              window.clearTimeout(silentRefreshTimerRef.current)
            }
            silentRefreshTimerRef.current = window.setTimeout(() => {
              silentRefreshTimerRef.current = null
              if (!cancelled && mountedRef.current) {
                void fetchQueue({ silent: true })
              }
            }, 300)
          }
        }
        setSseStatus('connected')
      } catch {}
    })
    return () => {
      cancelled = true
      if (silentRefreshTimerRef.current !== null) {
        window.clearTimeout(silentRefreshTimerRef.current)
        silentRefreshTimerRef.current = null
      }
      es.close()
    }
  }, [sseNonce])

  const closeDetail = () => {
    detailSeqRef.current += 1
    detailSessionRef.current += 1
    detailTargetRef.current = null
    setDetailTarget(null)
    setDetailData(null)
    setDetailError(null)
  }

  // P1-03A3: React immediately when global cacheEpoch / accountScope changes (account switch / identity loss / logout)
  useEffect(() => {
    return subscribeClientCacheEpoch(({ epoch, accountScope }) => {
      if (epoch === knownEpochRef.current && accountScope === knownScopeRef.current) return
      knownEpochRef.current = epoch
      knownScopeRef.current = accountScope
      queueSeqRef.current += 1
      defaultViewSseVersionRef.current += 1
      lastCountsKeyRef.current = ''
      if (silentRefreshTimerRef.current !== null) {
        window.clearTimeout(silentRefreshTimerRef.current)
        silentRefreshTimerRef.current = null
      }
      detailSeqRef.current += 1
      detailSessionRef.current += 1
      detailTargetRef.current = null
      setQueueData(null)
      setLoadError(null)
      setSelectedGroups(new Set())
      setConfirmState(null)
      setDetailTarget(null)
      setDetailData(null)
      setDetailError(null)
      setDetailLoading(false)
      setPage(1)
      setSseNonce((n) => n + 1)
    })
  }, [])

  useOverlayLayer(Boolean(detailTarget), closeDetail, {
    priority: OVERLAY_PRIORITY.DRAWER,
    containerRef: drawerRef,
  })

  const pageTasks = queueData?.tasks || []
  const counts = queueData?.counts || { all: 0, run: 0, retry: 0, done: 0, fail: 0 }
  const persistedCounts = queueData?.persisted_counts || counts
  const itemCounts = queueData?.item_counts
  const retryBudget = queueData?.retry_budget
  const failedItemsTotal = itemCounts?.failed_items ?? retryBudget?.backlog_items ?? 0
  const dueRetryItemsTotal = itemCounts?.due_retry_items ?? retryBudget?.due_items ?? 0
  const clearableCategoryCount =
    filter === 'done' || filter === 'fail' ? (persistedCounts[filter] ?? counts[filter] ?? 0) : 0

  const totalMatched =
    queueData?.total_matched ??
    (debouncedQuery ? pageTasks.length : counts[filter] ?? pageTasks.length)
  const totalPages = Math.max(1, queueData?.total_pages ?? Math.ceil(totalMatched / LIST_PAGE_SIZE))
  const safePage = Math.max(1, Math.min(page, totalPages))

  const selectableGroupIds = useMemo(
    () => pageTasks.filter((t) => t.kind === 'group').map((t) => t.id),
    [pageTasks],
  )

  // P2-04: Prune selectedGroups to currently visible page groups
  useEffect(() => {
    const visibleSet = new Set(selectableGroupIds)
    setSelectedGroups((prev) => {
      if (prev.size === 0) return prev
      let changed = false
      const next = new Set<string>()
      prev.forEach((id) => {
        if (visibleSet.has(id)) next.add(id)
        else changed = true
      })
      return changed ? next : prev
    })
  }, [selectableGroupIds])

  const allPageSelected =
    selectableGroupIds.length > 0 && selectableGroupIds.every((id) => selectedGroups.has(id))
  const selectedCount = selectedGroups.size
  const isSearchPending = !privacyMode && searchInput.trim() !== debouncedQuery

  const isSearchPendingRef = useRef(isSearchPending)
  isSearchPendingRef.current = isSearchPending
  const visibleGroupIdSetRef = useRef<Set<string>>(new Set())
  visibleGroupIdSetRef.current = new Set(selectableGroupIds)
  const selectedGroupsRef = useRef<Set<string>>(selectedGroups)
  selectedGroupsRef.current = selectedGroups

  const handleFilterChange = (next: TaskFilter) => {
    setFilter(next)
    setPage(1)
    setSelectedGroups(new Set())
    onFilterChange?.(next)
  }

  const handlePageChange = (nextPage: number) => {
    const clamped = Math.max(1, Math.min(nextPage, totalPages))
    if (clamped === page) return
    setSelectedGroups(new Set())
    setPage(clamped)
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
    const startEpoch = getClientCacheEpoch()
    const startScope = getCurrentAccountScope()
    setDetailLoading(true)
    setDetailError(null)
    try {
      const res =
        kind === 'live' ? await api.getLiveTask(id) : await api.getGroupDetail(id, targetPage, mode)
      if (
        seq !== detailSeqRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      setDetailData(res)
    } catch (err: any) {
      if (
        seq !== detailSeqRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      const msg = err?.message || '获取任务明细失败'
      setDetailError(msg)
      toastPrivacyError(err, '获取任务明细失败')
    } finally {
      if (seq === detailSeqRef.current) {
        setDetailLoading(false)
      }
    }
  }

  const openDetail = (task: UnifiedTaskItem) => {
    detailSessionRef.current += 1
    detailTargetRef.current = { kind: task.kind, id: task.id }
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
    const openedSession = detailSessionRef.current
    setRetryingIds((prev) => {
      const next = new Set(prev)
      next.add(groupId)
      return next
    })
    try {
      const res = await api.retryGroup(groupId)
      if (res.ok) toastPrivacyMessage('success', '已触发立即重试', res.message)
      else toastPrivacyError(res.message ? new Error(res.message) : null, '触发重试失败')
      void fetchQueue()
      if (
        detailTargetRef.current?.kind === 'group' &&
        detailTargetRef.current?.id === groupId &&
        detailSessionRef.current === openedSession
      ) {
        void loadDetail('group', groupId, detailPageRef.current, detailModeRef.current)
      }
    } catch (err: any) {
      toastPrivacyError(err, '触发重试失败')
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
    setConfirmState({
      title: '删除任务组记录',
      description: '仅从本地队列移除该任务组记录，不会影响 115 网盘中已下载的文件。',
      rawTarget,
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
        if (detailTargetRef.current?.id === groupId) {
          closeDetail()
        }
        await fetchQueue()
      },
    })
  }

  const verifyBatchSelectionScope = (snapshotIds: string[]): boolean => {
    if (isSearchPendingRef.current) {
      toast.warning('搜索筛选尚未完成，已取消本次批量操作，请重新确认')
      return false
    }
    const liveVisible = visibleGroupIdSetRef.current
    const liveSelected = selectedGroupsRef.current
    const liveVisibleSelected: string[] = []
    liveSelected.forEach((id) => {
      if (liveVisible.has(id)) liveVisibleSelected.push(id)
    })
    const stillMatches =
      liveVisibleSelected.length === snapshotIds.length &&
      snapshotIds.every((id) => liveVisible.has(id) && liveSelected.has(id))
    if (!stillMatches) {
      setSelectedGroups(new Set(liveVisibleSelected))
      toast.warning('当前筛选结果或选中范围已变化，已中止批量操作并更新选中集，请重新确认')
      return false
    }
    return true
  }

  const requestBatchRetry = () => {
    if (batchBusy || isSearchPending) return
    const ids = selectableGroupIds.filter((id) => selectedGroups.has(id))
    if (ids.length === 0) return
    setConfirmState({
      title: `批量立即重试 (${ids.length} 组)`,
      description: '将对所选任务组中的未完成链接立即重新投递至 115 云端离线下载。',
      confirmLabel: '立即重试已选',
      tone: 'info',
      run: async () => {
        if (!verifyBatchSelectionScope(ids)) return
        setBatchBusy(true)
        try {
          const res = await api.batchRetryGroups(ids)
          if (res.rate_limited) {
            toast.warning(
              getPrivacySafeErrorMessage(
                res.error ? new Error(res.error) : null,
                `115 接口限流：已重试 ${res.retried} 组，剩余请稍后再试`,
              ),
            )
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
    if (batchBusy || isSearchPending) return
    const ids = selectableGroupIds.filter((id) => selectedGroups.has(id))
    if (ids.length === 0) return
    setConfirmState({
      title: `批量删除任务记录 (${ids.length} 组)`,
      description: '将从本地数据库移除选中的任务组记录，不影响 115 网盘中的实际文件。',
      confirmLabel: '确认批量删除',
      tone: 'danger',
      run: async () => {
        if (!verifyBatchSelectionScope(ids)) return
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

  const requestClearCategory = async (cat: 'done' | 'fail') => {
    if (clearPreviewLoading || confirmBusy) return
    const label = cat === 'done' ? '已完成' : '已失败'
    const startEpoch = getClientCacheEpoch()
    const startScope = getCurrentAccountScope()
    setClearPreviewLoading(true)
    try {
      const preview = await api.previewClearGroups(cat)
      if (
        !mountedRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      if (preview.group_count === 0) {
        toast.info(`当前没有可清空的「${label}」持久化任务组记录`)
        return
      }
      const consequences: string[] = [
        `清空范围：全库持久化「${label}」任务组共 ${preview.group_count.toLocaleString()} 个（含 ${preview.item_count.toLocaleString()} 条本地链接记录）`,
        '正在运行中的活跃任务组会自动保留，不会被误删',
        '仅清理本地 SQLite 历史记录，绝不影响 115 网盘文件',
      ]
      if (preview.oldest_created_text && preview.newest_created_text) {
        consequences.splice(
          1,
          0,
          `时间跨度：${preview.oldest_created_text} 至 ${preview.newest_created_text}`,
        )
      }
      setConfirmState({
        title: `清空全部「${label}」记录 (${preview.group_count.toLocaleString()} 组)`,
        description: `将清空本地数据库中全部 ${preview.group_count.toLocaleString()} 个「${label}」任务组（共 ${preview.item_count.toLocaleString()} 条本地链接记录），操作范围与当前分类全量统计完全一致，绝不影响 115 网盘文件。`,
        consequences,
        confirmLabel: `确认清空 (${preview.group_count.toLocaleString()} 组)`,
        tone: 'danger',
        run: async () => {
          const res = await api.clearGroups(cat)
          const itemsText =
            typeof res.removed_items === 'number'
              ? `（共 ${res.removed_items.toLocaleString()} 条链接记录）`
              : ''
          toast.success(`已清空 ${res.removed.toLocaleString()} 个${label}任务组${itemsText}`)
          setSelectedGroups(new Set())
          setPage(1)
          await fetchQueue({ filter, page: 1, query: debouncedQuery })
        },
      })
    } catch (err: any) {
      if (
        !mountedRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      const fallbackCount = persistedCounts[cat] ?? counts[cat] ?? 0
      if (fallbackCount === 0) {
        toast.info(`当前没有可清空的「${label}」持久化任务组记录`)
        return
      }
      toast.warning(
        `清空预检暂不可用，已回退使用全库统计（${fallbackCount.toLocaleString()} 组）`,
      )
      setConfirmState({
        title: `清空全部「${label}」记录 (${fallbackCount.toLocaleString()} 组)`,
        description: `将清空本地数据库中全部 ${fallbackCount.toLocaleString()} 个「${label}」任务组（含其全部本地链接记录），操作范围与当前分类全量统计完全一致，绝不影响 115 网盘文件。`,
        consequences: [
          '正在运行中的活跃任务组会自动保留，不会被误删',
          '仅清理本地 SQLite 历史记录，绝不影响 115 网盘文件',
        ],
        confirmLabel: `确认清空 (${fallbackCount.toLocaleString()} 组)`,
        tone: 'danger',
        run: async () => {
          const res = await api.clearGroups(cat)
          const itemsText =
            typeof res.removed_items === 'number'
              ? `（共 ${res.removed_items.toLocaleString()} 条链接记录）`
              : ''
          toast.success(`已清空 ${res.removed.toLocaleString()} 个${label}任务组${itemsText}`)
          setSelectedGroups(new Set())
          setPage(1)
          await fetchQueue({ filter, page: 1, query: debouncedQuery })
        },
      })
    } finally {
      if (mountedRef.current) {
        setClearPreviewLoading(false)
      }
    }
  }

  const runConfirm = async () => {
    if (!confirmState) return
    setConfirmBusy(true)
    try {
      await confirmState.run()
      setConfirmState(null)
    } catch (err: any) {
      toastPrivacyError(err, '操作执行失败')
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
          disabled={batchBusy || isSearchPending}
          className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-50"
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
            disabled={batchBusy || isSearchPending}
            onClick={requestBatchRetry}
            className="em-btn-primary h-7 px-3 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-50"
          >
            <RotateCcw className="w-3 h-3" />
            批量重试
          </button>
          <button
            type="button"
            disabled={batchBusy || isSearchPending}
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
          {debouncedQuery
            ? `全库匹配 ${totalMatched.toLocaleString()} 组 · `
            : `当前筛选共 ${totalMatched.toLocaleString()} 组 · `}
          第 {safePage} / {totalPages} 页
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
          <p className="text-xs mt-0.5 tabular-nums leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
            自动重试：
            {queueData?.auto_retry_enabled
              ? `已开启（上限 ${queueData.retry_max_wait_label || '24小时'}）`
              : '已关闭（可点击单行重试或展开逐条磁力明细抽屉）'}
            {retryBudget && (
              <>
                {' · '}
                {retryBudget.daily_limit === 0
                  ? '今日自动提交已暂停（每日上限 0）'
                  : `今日预算 ${retryBudget.daily_used.toLocaleString()} / ${retryBudget.daily_limit.toLocaleString()} 条（每轮 ${retryBudget.per_round} 条 · ${retryBudget.backlog_strategy_label}）`}
              </>
            )}
          </p>
          {(failedItemsTotal > 0 || (counts.retry ?? 0) > 0) && (
            <div
              className="mt-1 inline-flex flex-wrap items-center gap-1.5 text-xs tabular-nums"
              style={{ color: 'var(--warning)' }}
            >
              <Clock className="w-3.5 h-3.5 shrink-0" />
              <span>
                待重试积压：{(counts.retry ?? 0).toLocaleString()} 组 · 共{' '}
                {failedItemsTotal.toLocaleString()} 条未完成链接
                {dueRetryItemsTotal > 0
                  ? `（其中 ${dueRetryItemsTotal.toLocaleString()} 条已到期可提交）`
                  : ''}
              </span>
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {(filter === 'done' || filter === 'fail') && clearableCategoryCount > 0 && (
            <button
              type="button"
              disabled={clearPreviewLoading || confirmBusy}
              onClick={() => void requestClearCategory(filter)}
              className="em-btn-danger h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5 tabular-nums disabled:opacity-50"
            >
              {clearPreviewLoading ? (
                <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin shrink-0" />
              ) : (
                <Trash2 className="w-3.5 h-3.5 shrink-0" />
              )}
              <span>
                清空全部{filter === 'done' ? '已完成' : '已失败'} ({clearableCategoryCount.toLocaleString()} 组)
              </span>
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
          <div className="relative flex-1 sm:flex-none sm:w-72">
            <Search
              className="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
              style={{ color: 'var(--text-muted)' }}
            />
            <input
              type="text"
              aria-label="全库关键词搜索任务队列"
              value={privacyMode ? '' : searchInput}
              disabled={privacyMode}
              readOnly={privacyMode}
              onChange={(e) => {
                if (!privacyMode) setSearchInput(e.target.value)
              }}
              placeholder={
                privacyMode
                  ? '隐私脱敏模式已暂停关键词搜索'
                  : '全库搜索任务名称、目录、磁力或 ID…'
              }
              className="em-input h-8 pl-8 pr-8 text-base sm:text-xs disabled:opacity-60 disabled:cursor-not-allowed"
            />
            {!privacyMode && searchInput && (
              <button
                type="button"
                onClick={() => {
                  setSearchInput('')
                  setDebouncedQuery('')
                  setPage(1)
                }}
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
      {(totalMatched > 0 || pageTasks.length > 0) && (
        <PaginationBar
          position="top"
          page={safePage}
          totalPages={totalPages}
          totalCount={totalMatched}
          loading={loading}
          onPageChange={handlePageChange}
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
                {getPrivacySafeErrorMessage(loadError, '加载任务队列失败，请检查服务连接后重试', privacyMode)}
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
        ) : pageTasks.length === 0 ? (
          <div className="py-12 px-4 text-center space-y-2">
            <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {debouncedQuery
                ? `未在全库找到包含「${debouncedQuery}」的任务记录`
                : '当前筛选条件下暂无任务记录'}
            </div>
            {debouncedQuery && (
              <button
                type="button"
                onClick={() => {
                  setSearchInput('')
                  setDebouncedQuery('')
                  setPage(1)
                }}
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
                                className="relative p-1 rounded after:content-[''] after:absolute after:-inset-2.5"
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
                            className="relative p-1 mt-0.5 shrink-0 after:content-[''] after:absolute after:-inset-2.5"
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
      {(totalMatched > 0 || pageTasks.length > 0) && (totalPages > 1 || selectedCount > 0) && (
        <PaginationBar
          position="bottom"
          page={safePage}
          totalPages={totalPages}
          totalCount={totalMatched}
          loading={loading}
          onPageChange={handlePageChange}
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
                      {getPrivacySafeErrorMessage(detailError, '读取任务明细失败，请稍后重试', privacyMode)}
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
        targetLabel={
          confirmState?.rawTarget
            ? privacyMode
              ? maskResourceName(confirmState.rawTarget)
              : confirmState.rawTarget
            : undefined
        }
        consequences={confirmState?.consequences}
        confirmLabel={confirmState?.confirmLabel || '确认'}
        tone={confirmState?.tone || 'danger'}
        loading={confirmBusy}
        onConfirm={runConfirm}
        onCancel={() => setConfirmState(null)}
      />
    </motion.div>
  )
}
