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
  confirmLabel: string
  tone: 'danger' | 'warning' | 'info'
  run: () => Promise<void>
}

export default function TasksPage({ initialFilter, onFilterChange }: Props) {
  const { privacyMode } = usePrivacyMode()
  const initialCache = isKnownAccountScope(getCurrentAccountScope()) ? getCachedTasks() : null

  const [filter, setFilter] = useState<TaskFilter>(initialFilter || 'all')
  const [page, setPage] = useState(1)
  const [searchInput, setSearchInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')

  const [queueData, setQueueData] = useState<TasksListResponse | null>(initialCache)
  const [loading, setLoading] = useState(!initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [sseState, setSseState] = useState<'connecting' | 'connected' | 'disconnected'>('connecting')
  const [sseReconnectNonce, setSseReconnectNonce] = useState(0)

  // Version & request sequence guards: prevent stale HTTP fetch from overwriting newer SSE push
  const dataVersionRef = useRef(0)
  const fetchSeqRef = useRef(0)
  const knownEpochRef = useRef(getClientCacheEpoch())
  const knownScopeRef = useRef(getCurrentAccountScope())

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

  // 200ms debounced local search
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(searchInput.trim().toLowerCase())
      setPage(1)
    }, 200)
    return () => window.clearTimeout(timer)
  }, [searchInput])

  // Clear search input & debounced query immediately when entering privacy mode (anti-side-channel)
  useEffect(() => {
    if (privacyMode) {
      setSearchInput('')
      setDebouncedQuery('')
    }
  }, [privacyMode])

  const fetchQueue = async () => {
    const seq = ++fetchSeqRef.current
    const startVersion = dataVersionRef.current
    const startEpoch = getClientCacheEpoch()
    const startScope = getCurrentAccountScope()
    knownEpochRef.current = startEpoch
    knownScopeRef.current = startScope
    setLoading(true)
    setLoadError(null)
    try {
      const res = await api.listTasks('all', 200)
      if (
        seq !== fetchSeqRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      // Do not overwrite fresher SSE push that arrived while HTTP request was in flight
      if (dataVersionRef.current > startVersion) return
      dataVersionRef.current += 1
      if (isKnownAccountScope(startScope)) {
        setCachedTasks(res, startEpoch)
      }
      setQueueData(res)
    } catch (err: any) {
      if (
        seq !== fetchSeqRef.current ||
        startEpoch !== getClientCacheEpoch() ||
        startScope !== getCurrentAccountScope()
      ) {
        return
      }
      const msg = err?.message || '加载任务队列失败'
      setLoadError(msg)
      toastPrivacyError(err, '加载任务队列失败')
    } finally {
      if (seq === fetchSeqRef.current) {
        setLoading(false)
      }
    }
  }

  useEffect(() => {
    let cancelled = false
    const sseEpoch = getClientCacheEpoch()
    const sseScope = getCurrentAccountScope()
    void fetchQueue()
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
        dataVersionRef.current += 1
        if (isKnownAccountScope(sseScope)) {
          setCachedTasks(parsed, sseEpoch)
        }
        setQueueData(parsed)
        setLoadError(null)
        setLoading(false)
        setSseState('connected')
      } catch {}
    })
    return () => {
      cancelled = true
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
      dataVersionRef.current += 1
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
      setSseReconnectNonce((n) => n + 1)
    })
  }, [])

  useOverlayLayer(Boolean(detailTarget), closeDetailDrawer, {
    priority: OVERLAY_PRIORITY.DRAWER,
    containerRef: drawerRef,
  })

  const allTasks = queueData?.tasks || []
  const counts = queueData?.counts || { all: 0, run: 0, retry: 0, done: 0, fail: 0 }

  const visibleTasks = useMemo(() => {
    const byCat = filter === 'all' ? allTasks : allTasks.filter((t) => t.category === filter)
    if (!debouncedQuery) return byCat
    return byCat.filter((t) => {
      if (privacyMode) {
        // Under privacy mode, search ONLY matches masked display fields (never raw title/ID)
        const maskedTitle = maskResourceName(t.title || t.id)
        const statusLabel = getCategoryMeta(t.category).label
        const hay = `${maskedTitle} ${statusLabel} ${t.next_retry_text || ''}`.toLowerCase()
        return hay.includes(debouncedQuery)
      }
      const hay = `${t.title || ''} ${t.id || ''} ${t.stage || ''} ${t.next_retry_text || ''}`.toLowerCase()
      return hay.includes(debouncedQuery)
    })
  }, [allTasks, filter, debouncedQuery, privacyMode])

  const totalPages = Math.max(1, Math.ceil(visibleTasks.length / LIST_PAGE_SIZE))
  const safePage = Math.min(page, totalPages)
  const pageTasks = visibleTasks.slice((safePage - 1) * LIST_PAGE_SIZE, safePage * LIST_PAGE_SIZE)

  useEffect(() => {
    if (page > totalPages) setPage(totalPages)
  }, [page, totalPages])

  const visibleGroupIds = useMemo(
    () => visibleTasks.filter((t) => t.kind === 'group').map((t) => t.id),
    [visibleTasks],
  )

  // P2-04: Prune selectedGroups to currently visible filtered/searched groups
  useEffect(() => {
    const visibleSet = new Set(visibleGroupIds)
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
  }, [visibleGroupIds])

  const selectableGroupIds = pageTasks.filter((t) => t.kind === 'group').map((t) => t.id)
  const allPageSelected =
    selectableGroupIds.length > 0 && selectableGroupIds.every((id) => selectedGroups.has(id))
  const selectedCount = selectedGroups.size
  const isSearchPending = searchInput.trim().toLowerCase() !== debouncedQuery

  const isSearchPendingRef = useRef(isSearchPending)
  isSearchPendingRef.current = isSearchPending
  const visibleGroupIdSetRef = useRef<Set<string>>(new Set())
  visibleGroupIdSetRef.current = new Set(visibleGroupIds)
  const selectedGroupsRef = useRef<Set<string>>(selectedGroups)
  selectedGroupsRef.current = selectedGroups

  const handleFilterSelect = (next: TaskFilter) => {
    setFilter(next)
    setPage(1)
    setSelectedGroups(new Set())
    if (onFilterChange) onFilterChange(next)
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
    const ids = visibleGroupIds.filter((id) => selectedGroups.has(id))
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
    const ids = visibleGroupIds.filter((id) => selectedGroups.has(id))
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
          {debouncedQuery ? `匹配 ${visibleTasks.length} 条 · ` : `当前筛选共 ${visibleTasks.length} 条 · `}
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
          <p className="text-xs mt-1" style={{ color: 'var(--text-secondary)' }}>
            自动重试：
            {queueData?.auto_retry_enabled
              ? `已开启（上限 ${queueData.retry_max_wait_label}）`
              : '已关闭（可进入任务详情手动重试或开启批量模式）'}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {(filter === 'done' || filter === 'fail') && (counts[filter] ?? 0) > 0 && (
            <button
              type="button"
              onClick={() => requestClearCategory(filter)}
              className="h-9 px-3 rounded-xl text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer transition-transform active:scale-[0.97]"
              style={{
                backgroundColor: 'var(--danger-soft)',
                color: 'var(--danger)',
                border: '1px solid var(--danger-border)',
              }}
            >
              <Trash2 className="w-3.5 h-3.5" />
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

        <div className="relative w-full sm:w-64 shrink-0">
          <Search
            className="w-4 h-4 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
            style={{ color: 'var(--text-muted)' }}
          />
          <input
            type="text"
            aria-label="按关键词筛选任务队列"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            placeholder="搜索任务标题、阶段或 ID…"
            className="prism-input h-9 pl-9 pr-8 text-base sm:text-xs"
          />
          {searchInput && (
            <button
              type="button"
              onClick={() => {
                setSearchInput('')
                setDebouncedQuery('')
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
      ) : visibleTasks.length === 0 ? (
        <div className="prism-card rounded-2xl py-12 text-center space-y-2">
          <div className="text-xs sm:text-sm" style={{ color: 'var(--text-secondary)' }}>
            {debouncedQuery
              ? `未找到包含「${searchInput.trim()}」的任务记录`
              : '当前筛选下暂无任务记录'}
          </div>
          {debouncedQuery && (
            <button
              type="button"
              onClick={() => {
                setSearchInput('')
                setDebouncedQuery('')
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
        confirmLabel={confirmState?.confirmLabel || '确认'}
        tone={confirmState?.tone || 'danger'}
        loading={confirmBusy}
        onConfirm={runConfirm}
        onCancel={() => setConfirmState(null)}
      />
    </motion.div>
  )
}
