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
  Search,
  WifiOff,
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
  type TaskDetailItem,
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
  getPrivacySafeMessage,
  maskLink,
  maskPath,
  maskResourceName,
  toastPrivacyError,
  toastPrivacyMessage,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { PaginationBar } from '../components/PaginationBar'

interface Props {
  initialFilter?: TaskFilter
  onFilterChange?: (next: TaskFilter) => void
}

const LIST_PAGE_SIZE = 15

function getCategoryMeta(cat: string) {
  switch (cat) {
    case 'run':
      return { label: '进行中', bg: 'var(--info-soft)', fg: 'var(--info)', border: 'var(--info-border)', bar: 'var(--info)' }
    case 'retry':
      return { label: '待重试', bg: 'var(--warning-soft)', fg: 'var(--warning)', border: 'var(--warning-border)', bar: 'var(--warning)' }
    case 'fail':
      return { label: '已失败', bg: 'var(--danger-soft)', fg: 'var(--danger)', border: 'var(--danger-border)', bar: 'var(--danger)' }
    default:
      return { label: '已完成', bg: 'var(--success-soft)', fg: 'var(--success)', border: 'var(--success-border)', bar: 'var(--success)' }
  }
}

function getDetailItemReason(it: TaskDetailItem): string | null {
  const rec = it as TaskDetailItem & {
    error?: string
    reason?: string
    message?: string
    fail_reason?: string
  }
  const raw = rec.fail_reason || rec.reason || rec.error || rec.message
  if (typeof raw === 'string' && raw.trim()) return raw.trim()
  if (it.status === 'dead') return '已达到重试上限，任务标记为失败'
  if (it.status === 'failed') return '离线投递失败，等待下轮自动/手动重试'
  return null
}

function getDetailItemNextRetry(it: TaskDetailItem, fallback?: string): string | null {
  const rec = it as TaskDetailItem & { next_retry_text?: string }
  if (typeof rec.next_retry_text === 'string' && rec.next_retry_text.trim()) {
    return rec.next_retry_text.trim()
  }
  if (it.status === 'failed' && fallback) return fallback
  return null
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
  const [page, setPage] = useState(1)
  const [searchInput, setSearchInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')

  const [queueData, setQueueData] = useState<TasksListResponse | null>(initialCache)
  const [loading, setLoading] = useState(!initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [sseState, setSseState] = useState<'connecting' | 'connected' | 'disconnected'>('connecting')
  const [sseReconnectNonce, setSseReconnectNonce] = useState(0)
  const [clearPreviewLoading, setClearPreviewLoading] = useState(false)

  // Version, view & request sequence guards: prevent stale HTTP fetch or SSE push from clobbering active page/filter/search
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])
  const defaultViewSseVersionRef = useRef(0)
  const fetchSeqRef = useRef(0)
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

  // On-demand batch mode (clean browsing by default)
  const [batchMode, setBatchMode] = useState(false)
  const [selectedGroups, setSelectedGroups] = useState<Set<string>>(new Set())
  const [batchBusy, setBatchBusy] = useState(false)

  // Detail drawer state with detailSeqRef + detailSessionRef anti-stale guards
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

  // Independent per-group retry tracking via Set<string>
  const [retryingIds, setRetryingIds] = useState<Set<string>>(new Set())
  const drawerRef = useRef<HTMLDivElement | null>(null)

  // Unified DangerConfirmModal state
  const [confirmState, setConfirmState] = useState<ConfirmAction | null>(null)
  const [confirmBusy, setConfirmBusy] = useState(false)

  // Sync URL filter prop changes (deep-link / browser Back/Forward)
  useEffect(() => {
    const next = initialFilter || 'all'
    setFilter((prev) => {
      if (prev !== next) {
        setPage(1)
        setSelectedGroups(new Set())
      }
      return next
    })
  }, [initialFilter])

  // 250ms debounced server-side search
  useEffect(() => {
    if (privacyMode) {
      setDebouncedQuery('')
      return
    }
    const nextQuery = searchInput.trim()
    const timer = window.setTimeout(() => {
      setDebouncedQuery((prev) => {
        if (prev !== nextQuery) {
          setPage(1)
          setSelectedGroups(new Set())
        }
        return nextQuery
      })
    }, 250)
    return () => window.clearTimeout(timer)
  }, [searchInput, privacyMode])

  // Clear search input & debounced query immediately when entering privacy mode (anti-side-channel)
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
    const seq = ++fetchSeqRef.current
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
        seq !== fetchSeqRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      // On default view only, do not overwrite a fresher SSE push that arrived while HTTP request was in flight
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
        seq !== fetchSeqRef.current ||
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
      if (mountedRef.current && seq === fetchSeqRef.current && !opts?.silent) {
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
  }, [filter, page, debouncedQuery, sseReconnectNonce])

  useEffect(() => {
    let cancelled = false
    const sseEpoch = getClientCacheEpoch()
    const sseScope = getCurrentAccountScope()
    setSseState('connecting')
    const es = new EventSource('/api/v1/events/stream', { withCredentials: true })
    es.onopen = () => {
      if (!cancelled) setSseState('connected')
    }
    es.onerror = () => {
      if (!cancelled) setSseState('disconnected')
    }
    es.addEventListener('auth_expired', () => {
      es.close()
      if (cancelled) return
      setSseState('disconnected')
      // P2-05: Confirm session expiration via /api/v1/auth/me before logging out
      void verifySessionAfterAuthExpired().then((result) => {
        if (cancelled) return
        if (result === 'valid') {
          setSseReconnectNonce((n) => n + 1)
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
        setSseState('connected')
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
  }, [sseReconnectNonce])

  const closeDetailDrawer = () => {
    detailSeqRef.current += 1
    detailSessionRef.current += 1
    detailTargetRef.current = null
    setDetailTarget(null)
    setDetailData(null)
    setDetailError(null)
    setDetailLoading(false)
  }

  // P1-03A3: React immediately when global cacheEpoch / accountScope changes (account switch / identity loss / logout)
  useEffect(() => {
    return subscribeClientCacheEpoch(({ epoch, accountScope }) => {
      if (epoch === knownEpochRef.current && accountScope === knownScopeRef.current) return
      knownEpochRef.current = epoch
      knownScopeRef.current = accountScope
      fetchSeqRef.current += 1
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
      setSseReconnectNonce((n) => n + 1)
    })
  }, [])

  useOverlayLayer(Boolean(detailTarget), closeDetailDrawer, {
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

  const handleFilterSelect = (next: TaskFilter) => {
    setFilter(next)
    setPage(1)
    setSelectedGroups(new Set())
    if (onFilterChange) onFilterChange(next)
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

  const loadDetail = async (kind: string, id: string, targetPage = 1, mode: 'all' | 'failed' = 'all') => {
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
      description: '仅从本地任务队列移除该批次记录，不会删除 115 网盘中已下载的文件。',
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
          closeDetailDrawer()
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
      description: '将对所选任务组中的未完成链接立刻重新投递至 115 云端离线任务。',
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
                '触发 115 接口限流，部分任务未重试，请稍后再试',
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
      description: '将从本地数据库移除选中的任务组记录，不会影响 115 网盘中的实际文件。',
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
          className="prism-btn-secondary h-8 px-2.5 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-50"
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
          <span className="font-semibold tabular-nums" style={{ color: 'var(--accent)' }}>
            已选 {selectedCount} 组
          </span>
          <button
            type="button"
            disabled={batchBusy || isSearchPending}
            onClick={requestBatchRetry}
            className="prism-btn-primary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-50"
          >
            <RotateCcw className="w-3 h-3" />
            批量重试
          </button>
          <button
            type="button"
            disabled={batchBusy || isSearchPending}
            onClick={requestBatchDelete}
            className="h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1 cursor-pointer transition-transform active:scale-[0.97] disabled:opacity-50"
            style={{
              backgroundColor: 'var(--danger-solid, var(--danger))',
              color: 'var(--danger-solid-fg, #FFFFFF)',
            }}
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
      transition={{ duration: 0.2, ease: [0.23, 1, 0.32, 1] }}
      className="space-y-5"
    >
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="text-xl sm:text-2xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
              任务队列
            </h1>
            {sseState === 'connected' ? (
              <span
                className="inline-flex items-center gap-1.5 text-xs font-medium px-2.5 py-0.5 rounded-full"
                style={{
                  backgroundColor: 'var(--success-soft)',
                  color: 'var(--success)',
                  border: '1px solid var(--success-border)',
                }}
              >
                <Radio className="w-3.5 h-3.5" />
                SSE 实时同步
              </span>
            ) : sseState === 'disconnected' ? (
              <span className="inline-flex items-center gap-1.5">
                <span
                  className="inline-flex items-center gap-1.5 text-xs font-medium px-2.5 py-0.5 rounded-full"
                  style={{
                    backgroundColor: 'var(--danger-soft)',
                    color: 'var(--danger)',
                    border: '1px solid var(--danger-border)',
                  }}
                >
                  <WifiOff className="w-3.5 h-3.5" />
                  实时流已断开
                </span>
                <button
                  type="button"
                  onClick={() => setSseReconnectNonce((n) => n + 1)}
                  className="prism-btn-secondary h-7 px-2.5 rounded-lg text-xs inline-flex items-center gap-1"
                >
                  <RefreshCw className="w-3 h-3" style={{ color: 'var(--accent)' }} />
                  重新连接
                </button>
              </span>
            ) : (
              <span
                className="inline-flex items-center gap-1.5 text-xs font-medium px-2.5 py-0.5 rounded-full"
                style={{
                  backgroundColor: 'var(--warning-soft)',
                  color: 'var(--warning)',
                  border: '1px solid var(--warning-border)',
                }}
              >
                <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" />
                正在建立实时流…
              </span>
            )}
          </div>
          <p className="text-xs mt-1 tabular-nums leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
            自动重试：
            {queueData?.auto_retry_enabled
              ? `已开启（上限 ${queueData.retry_max_wait_label || '24小时'}）`
              : '已关闭（可进入任务详情手动重试或开启批量模式）'}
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
              className="mt-1.5 inline-flex flex-wrap items-center gap-1.5 text-xs tabular-nums"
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
              className="h-9 px-3 rounded-xl text-xs font-medium inline-flex items-center gap-1.5 tabular-nums cursor-pointer transition-transform active:scale-[0.97] disabled:opacity-50"
              style={{
                backgroundColor: 'var(--danger-soft)',
                color: 'var(--danger)',
                border: '1px solid var(--danger-border)',
              }}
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
            className="h-9 px-3 rounded-xl text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer transition-[background-color,color,transform] duration-150 active:scale-[0.97]"
            style={{
              backgroundColor: batchMode ? 'var(--accent-soft)' : 'var(--bg-subtle)',
              color: batchMode ? 'var(--accent)' : 'var(--text-primary)',
              border: `1px solid ${batchMode ? 'var(--accent-border)' : 'var(--border-control)'}`,
            }}
          >
            <ListChecks className="w-3.5 h-3.5" />
            {batchMode ? '退出批量' : '批量管理'}
          </button>
          <button
            type="button"
            onClick={() => void fetchQueue()}
            disabled={loading}
            className="prism-btn-secondary h-9 min-w-[88px] px-3.5 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 disabled:opacity-50"
          >
            <RefreshCw
              data-loading-spinner={loading ? 'true' : undefined}
              className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`}
              style={{ color: 'var(--accent)' }}
            />
            <span>{loading ? '同步中' : '刷新'}</span>
          </button>
        </div>
      </div>

      {/* Filter Segmented Control + Debounced 200ms Local Search */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div className="overflow-x-auto pb-1 no-scrollbar">
          <SegmentedControl<TaskFilter>
            ariaLabel="按任务状态筛选"
            value={filter}
            onChange={handleFilterSelect}
            options={[
              { value: 'all', label: '全部', badge: counts.all ?? 0 },
              { value: 'run', label: '进行中', badge: counts.run ?? 0 },
              { value: 'retry', label: '待重试', badge: counts.retry ?? 0 },
              { value: 'done', label: '已完成', badge: counts.done ?? 0 },
              { value: 'fail', label: '已失败', badge: counts.fail ?? 0 },
            ]}
          />
        </div>

        <div className="relative w-full sm:w-72 shrink-0">
          <Search
            className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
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
              privacyMode ? '隐私脱敏模式已暂停关键词搜索' : '全库搜索任务名称、目录、磁力或 ID…'
            }
            className="prism-input h-9 pl-9 pr-8 text-base sm:text-xs disabled:opacity-60 disabled:cursor-not-allowed"
          />
          {!privacyMode && searchInput && (
            <button
              type="button"
              onClick={() => {
                setSearchInput('')
                setDebouncedQuery('')
                setPage(1)
              }}
              aria-label="清空搜索词"
              className="absolute right-2 top-1/2 -translate-y-1/2 w-6 h-6 rounded-md inline-flex items-center justify-center cursor-pointer"
              style={{ color: 'var(--text-secondary)' }}
            >
              <X className="w-3.5 h-3.5" />
            </button>
          )}
        </div>
      </div>

      {/* Top Pagination + Batch Controls */}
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

      {/* Task Group List: Structural Skeleton / High-Contrast Error / Empty / Data */}
      {loading && !queueData ? (
        <div className="space-y-3" aria-busy="true" aria-label="正在加载任务队列">
          {[1, 2, 3, 4].map((n) => (
            <div key={n} className="prism-card rounded-2xl space-y-3">
              <div className="flex items-center justify-between gap-4">
                <div className="flex items-center gap-2.5 flex-1">
                  <div className="prism-skeleton h-5 w-16 rounded-full" />
                  <div className="prism-skeleton h-5 w-56 max-w-[60%]" />
                </div>
                <div className="prism-skeleton h-5 w-14" />
              </div>
              <div className="flex gap-3">
                <div className="prism-skeleton h-4 w-24" />
                <div className="prism-skeleton h-4 w-20" />
                <div className="prism-skeleton h-4 w-32" />
              </div>
              <div className="prism-skeleton h-1.5 w-full rounded-full" />
            </div>
          ))}
        </div>
      ) : !queueData && loadError ? (
        <div
          role="alert"
          className="rounded-2xl p-6 flex flex-col sm:flex-row sm:items-center justify-between gap-4"
          style={{
            backgroundColor: 'var(--danger-soft)',
            border: '1px solid var(--danger-border)',
          }}
        >
          <div className="flex items-start gap-3">
            <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
            <div className="space-y-1">
              <h2 className="text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
                加载任务队列失败
              </h2>
              <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
                {getPrivacySafeErrorMessage(loadError, '加载任务队列失败，请检查服务连接后重试', privacyMode)}
              </p>
            </div>
          </div>
          <button
            type="button"
            disabled={loading}
            onClick={() => void fetchQueue()}
            className="prism-btn-primary h-9 min-w-[116px] px-4 rounded-xl text-xs inline-flex items-center justify-center gap-1.5 shrink-0"
          >
            <RefreshCw
              data-loading-spinner={loading ? 'true' : undefined}
              className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`}
            />
            <span>{loading ? '重试中…' : '立即重试'}</span>
          </button>
        </div>
      ) : pageTasks.length === 0 ? (
        <div className="prism-card rounded-2xl py-12 text-center space-y-2">
          <div className="text-xs sm:text-sm" style={{ color: 'var(--text-secondary)' }}>
            {debouncedQuery
              ? `未在全库找到包含「${debouncedQuery}」的任务记录`
              : '当前筛选下暂无任务记录'}
          </div>
          {debouncedQuery && (
            <button
              type="button"
              onClick={() => {
                setSearchInput('')
                setDebouncedQuery('')
                setPage(1)
              }}
              className="prism-btn-secondary h-8 px-3 rounded-lg text-xs"
            >
              清空搜索关键词
            </button>
          )}
        </div>
      ) : (
        <div className="space-y-3">
          {pageTasks.map((t) => {
            const meta = getCategoryMeta(t.category)
            const pct = t.total > 0 ? Math.round((t.success / t.total) * 100) : 0
            const isSelectable = batchMode && t.kind === 'group'
            const isSelected = isSelectable && selectedGroups.has(t.id)
            const isRetrying = retryingIds.has(t.id)
            const isFailZero = t.category === 'fail' && pct === 0
            const canQuickRetry = t.kind === 'group' && (t.category === 'fail' || t.category === 'retry')

            return (
              <div
                key={`${t.kind}-${t.id}`}
                onClick={() => openDetail(t)}
                className="prism-card prism-row-hover rounded-2xl cursor-pointer transition-colors"
                style={{
                  borderColor: isSelected
                    ? 'var(--accent-border)'
                    : t.category === 'fail'
                    ? 'var(--danger-border)'
                    : 'var(--border-subtle)',
                  backgroundColor: isSelected ? 'var(--accent-soft)' : 'var(--bg-surface)',
                }}
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="flex items-start gap-2.5 min-w-0 flex-1">
                    {isSelectable && (
                      <button
                        type="button"
                        role="checkbox"
                        aria-checked={isSelected}
                        data-touch-target="true"
                        onClick={(e) => {
                          e.stopPropagation()
                          toggleGroupSelect(t.id)
                        }}
                        className="relative mt-0.5 p-0.5 rounded shrink-0 after:content-[''] after:absolute after:-inset-3"
                        aria-label={`选择任务组 ${privacyMode ? maskResourceName(t.title || t.id) : (t.title || t.id)}`}
                      >
                        {isSelected ? (
                          <CheckSquare className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                        ) : (
                          <Square className="w-4 h-4" style={{ color: 'var(--text-muted)' }} />
                        )}
                      </button>
                    )}
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className="text-xs font-medium px-2 py-0.5 rounded-full shrink-0"
                          style={{
                            backgroundColor: meta.bg,
                            color: meta.fg,
                            border: `1px solid ${meta.border}`,
                          }}
                        >
                          {meta.label}
                        </span>
                        <button
                          type="button"
                          onClick={(e) => {
                            e.stopPropagation()
                            openDetail(t)
                          }}
                          className="text-sm font-semibold truncate text-left hover:underline rounded-sm"
                          style={{ color: 'var(--text-primary)' }}
                        >
                          {privacyMode ? maskResourceName(t.title || t.id) : (t.title || t.id)}
                        </button>
                      </div>
                      <div
                        className="mt-2 flex flex-wrap items-center gap-x-3.5 gap-y-1 text-xs tabular-nums"
                        style={{ color: 'var(--text-secondary)' }}
                      >
                        <span>
                          成功 <strong style={{ color: 'var(--text-primary)' }}>{t.success}</strong> / {t.total}
                        </span>
                        <span>第 {t.attempt} 次尝试</span>
                        {t.stage && t.kind === 'live' && (
                          <span style={{ color: 'var(--info)' }}>{t.stage}</span>
                        )}
                        {t.next_retry_text && (
                          <span style={{ color: 'var(--warning)' }}>下次重试：{t.next_retry_text}</span>
                        )}
                        <span className="font-mono text-xs" style={{ color: 'var(--text-muted)' }}>
                          {t.created_text}
                        </span>
                      </div>
                    </div>
                  </div>

                  {/* Fixed-width right action/progress slot prevents layout shift across rows */}
                  <div className="flex items-center justify-end gap-2 shrink-0 min-w-[116px]">
                    {canQuickRetry && (
                      <button
                        type="button"
                        disabled={isRetrying}
                        onClick={(e) => {
                          e.stopPropagation()
                          void handleRetryGroup(t.id)
                        }}
                        className="prism-btn-secondary h-7 min-w-[68px] px-2 rounded-lg text-xs inline-flex items-center justify-center gap-1 whitespace-nowrap disabled:opacity-50"
                      >
                        {isRetrying ? (
                          <Loader2 data-loading-spinner="true" className="w-3 h-3 animate-spin" />
                        ) : (
                          <RotateCcw className="w-3 h-3" style={{ color: 'var(--accent)' }} />
                        )}
                        <span>{isRetrying ? '重试中' : '重试'}</span>
                      </button>
                    )}
                    <div
                      className="text-sm font-semibold tabular-nums text-right min-w-[42px]"
                      style={{ color: t.category === 'fail' ? 'var(--danger)' : 'var(--text-primary)' }}
                    >
                      {pct}%
                    </div>
                  </div>
                </div>

                {/* Progress Bar — 0% failed tasks still show unmistakable red status track */}
                <div
                  className="w-full h-1.5 rounded-full overflow-hidden mt-3.5"
                  style={{
                    backgroundColor: isFailZero ? 'var(--danger-soft)' : 'var(--bg-subtle)',
                    border: isFailZero ? '1px solid var(--danger-border)' : 'none',
                  }}
                >
                  <div
                    className="h-full rounded-full transition-[width] duration-300"
                    style={{
                      width: `${isFailZero ? 100 : Math.max(pct, t.category === 'run' ? 8 : 0)}%`,
                      backgroundColor: meta.bar,
                      opacity: isFailZero ? 0.85 : 1,
                    }}
                  />
                </div>
              </div>
            )
          })}
        </div>
      )}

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

      {/* Right Slide-Over Detail Drawer (Bottom Sheet on Mobile, Portaled to body) */}
      {detailTarget &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            ref={drawerRef}
            tabIndex={-1}
            className="fixed inset-0 z-[65] flex justify-end items-end sm:items-stretch outline-none"
            style={{
              backgroundColor: 'rgba(6, 8, 12, 0.62)',
              backdropFilter: 'blur(4px)',
              WebkitBackdropFilter: 'blur(4px)',
            }}
            onMouseDown={(e) => {
              if (e.target === e.currentTarget) closeDetailDrawer()
            }}
            role="dialog"
            aria-modal="true"
            aria-label="任务组明细抽屉"
          >
            <motion.div
              initial={{ opacity: 0, x: 24 }}
              animate={{ opacity: 1, x: 0 }}
              transition={{ duration: 0.22, ease: [0.32, 0.72, 0, 1] }}
              className="relative w-full sm:max-w-[600px] h-[86vh] sm:h-full rounded-t-3xl sm:rounded-none flex flex-col overflow-hidden"
              style={{
                backgroundColor: 'var(--bg-elevated)',
                borderLeft: '1px solid var(--border-control)',
                borderTop: '1px solid var(--border-control)',
              }}
            >
              {detailLoading && <div className="prism-thin-progress z-10" aria-hidden="true" />}

              {/* Drawer Header */}
              <div
                className="px-5 py-4 flex items-center justify-between gap-3 shrink-0"
                style={{ borderBottom: '1px solid var(--border-subtle)' }}
              >
                <div className="min-w-0">
                  <h2 className="text-base font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                    {detailData?.display_name || detailData?.title
                      ? privacyMode
                        ? maskResourceName(detailData.display_name || detailData.title)
                        : detailData.display_name || detailData.title
                      : '任务明细'}
                  </h2>
                  {detailData?.save_path && (
                    <p className="text-xs font-mono truncate mt-0.5" style={{ color: 'var(--text-secondary)' }}>
                      {privacyMode ? maskPath(detailData.save_path) : detailData.save_path}
                    </p>
                  )}
                </div>
                <button
                  type="button"
                  data-touch-target="true"
                  onClick={closeDetailDrawer}
                  aria-label="关闭明细抽屉"
                  className="w-9 h-9 rounded-xl inline-flex items-center justify-center cursor-pointer transition-transform active:scale-[0.95]"
                  style={{ color: 'var(--text-secondary)' }}
                >
                  <X className="w-5 h-5" />
                </button>
              </div>

              {/* Drawer Body */}
              <div className="p-5 overflow-y-auto flex-1 space-y-4">
                {detailLoading && !detailData ? (
                  <div className="space-y-3" aria-busy="true" aria-label="正在加载任务明细">
                    <div className="prism-skeleton h-16 w-full rounded-xl" />
                    {[1, 2, 3, 4, 5].map((n) => (
                      <div key={n} className="prism-skeleton h-14 w-full rounded-xl" />
                    ))}
                  </div>
                ) : detailError && !detailData ? (
                  <div
                    role="alert"
                    className="rounded-xl p-4 space-y-3 text-xs"
                    style={{
                      backgroundColor: 'var(--danger-soft)',
                      border: '1px solid var(--danger-border)',
                      color: 'var(--danger)',
                    }}
                  >
                    <div className="font-semibold" style={{ color: 'var(--text-primary)' }}>
                      {getPrivacySafeErrorMessage(detailError, '读取任务明细失败，请稍后重试', privacyMode)}
                    </div>
                    <button
                      type="button"
                      disabled={detailLoading}
                      onClick={() =>
                        void loadDetail(detailTarget.kind, detailTarget.id, detailPage, detailMode)
                      }
                      className="prism-btn-secondary h-8 px-3 rounded-lg text-xs"
                    >
                      重新读取
                    </button>
                  </div>
                ) : detailData ? (
                  <>
                    {detailData.kind === 'group' && (
                      <div
                        className="rounded-xl p-3.5 flex flex-wrap items-center justify-between gap-3 text-xs"
                        style={{
                          backgroundColor: 'var(--bg-subtle)',
                          border: '1px solid var(--border-subtle)',
                        }}
                      >
                        <div className="space-y-1 tabular-nums">
                          <div>
                            成功 <strong style={{ color: 'var(--success)' }}>{detailData.summary.success}</strong> · 待重试{' '}
                            <strong style={{ color: 'var(--warning)' }}>{detailData.summary.failed}</strong> · 已失败{' '}
                            <strong style={{ color: 'var(--danger)' }}>{detailData.summary.dead}</strong> · 共{' '}
                            <strong>{detailData.summary.total}</strong>
                          </div>
                          <div style={{ color: 'var(--text-secondary)' }}>
                            第 {detailData.attempt} 次尝试
                            {detailData.next_retry_text ? ` · 下次重试：${detailData.next_retry_text}` : ''}
                          </div>
                        </div>

                        <div className="flex flex-wrap items-center gap-2">
                          <button
                            type="button"
                            disabled={detailLoading}
                            onClick={() => {
                              const nextMode = detailMode === 'failed' ? 'all' : 'failed'
                              setDetailMode(nextMode)
                              setDetailPage(1)
                              void loadDetail('group', detailTarget.id, 1, nextMode)
                            }}
                            className="prism-btn-secondary h-8 px-2.5 rounded-lg text-xs disabled:opacity-45"
                          >
                            {detailMode === 'failed' ? '显示全部' : '只看未完成'}
                          </button>
                          {(detailData.summary.failed > 0 || detailData.summary.dead > 0) && (
                            <button
                              type="button"
                              onClick={() => void handleRetryGroup(detailData.group_id)}
                              disabled={retryingIds.has(detailData.group_id)}
                              className="prism-btn-primary h-8 min-w-[92px] px-3 rounded-lg text-xs inline-flex items-center justify-center gap-1 disabled:opacity-50"
                            >
                              {retryingIds.has(detailData.group_id) ? (
                                <Loader2 data-loading-spinner="true" className="w-3.5 h-3.5 animate-spin" />
                              ) : (
                                <RotateCcw className="w-3.5 h-3.5" />
                              )}
                              <span>{retryingIds.has(detailData.group_id) ? '重试中…' : '立即重试'}</span>
                            </button>
                          )}
                          <button
                            type="button"
                            disabled={detailLoading}
                            onClick={() =>
                              requestDeleteGroup(
                                detailData.group_id,
                                detailData.display_name || detailData.title,
                              )
                            }
                            className="h-8 px-2.5 rounded-lg inline-flex items-center justify-center cursor-pointer transition-transform active:scale-[0.95] disabled:opacity-45"
                            style={{
                              backgroundColor: 'var(--danger-soft)',
                              color: 'var(--danger)',
                              border: '1px solid var(--danger-border)',
                            }}
                            title="删除任务记录"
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
                      className="rounded-xl divide-y overflow-hidden"
                      style={{
                        backgroundColor: 'var(--bg-surface)',
                        border: '1px solid var(--border-subtle)',
                        borderColor: 'var(--border-subtle)',
                      }}
                    >
                      {(detailData.items || []).length === 0 ? (
                        <div className="p-8 text-center text-xs" style={{ color: 'var(--text-secondary)' }}>
                          当前筛选下暂无子条目
                        </div>
                      ) : (
                        (detailData.items || []).map((it) => {
                          const reason = getDetailItemReason(it)
                          const nextRetry = getDetailItemNextRetry(
                            it,
                            detailData.kind === 'group' ? detailData.next_retry_text : undefined,
                          )
                          return (
                            <div
                              key={it.index}
                              className="p-3.5 flex items-start justify-between gap-3 text-xs"
                              style={{ borderColor: 'var(--border-subtle)' }}
                            >
                              <div className="min-w-0 flex-1 space-y-1">
                                <div className="flex items-start gap-2">
                                  {it.status === 'success' ? (
                                    <CheckCircle2 className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--success)' }} />
                                  ) : it.status === 'failed' || it.status === 'dead' ? (
                                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--danger)' }} />
                                  ) : (
                                    <Clock className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--info)' }} />
                                  )}
                                  <span className="font-medium break-all" style={{ color: 'var(--text-primary)' }}>
                                    {privacyMode ? maskResourceName(it.name) : it.name}
                                  </span>
                                </div>
                                {(it.magnet || it.link) && (
                                  <div
                                    className="text-xs font-mono truncate pl-6"
                                    style={{ color: 'var(--text-muted)' }}
                                  >
                                    {privacyMode ? maskLink(it.magnet || it.link) : it.magnet || it.link}
                                  </div>
                                )}
                                {(reason || nextRetry) && (
                                  <div className="pl-6 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs">
                                    {reason && (
                                      <span style={{ color: it.status === 'dead' ? 'var(--danger)' : 'var(--warning)' }}>
                                        {getPrivacySafeMessage('任务执行异常，请稍后重试或关闭隐私模式查看详情', reason, privacyMode)}
                                      </span>
                                    )}
                                    {nextRetry && (
                                      <span className="tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                                        下次重试：{nextRetry}
                                      </span>
                                    )}
                                  </div>
                                )}
                              </div>
                              <span
                                className="shrink-0 text-xs tabular-nums min-w-[54px] text-right"
                                style={{
                                  color:
                                    it.status === 'dead'
                                      ? 'var(--danger)'
                                      : it.status === 'failed'
                                      ? 'var(--warning)'
                                      : 'var(--text-secondary)',
                                }}
                              >
                                {detailData.kind === 'live' ? `${it.percent ?? 0}%` : `第 ${it.attempt ?? 1} 次`}
                              </span>
                            </div>
                          )
                        })
                      )}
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
