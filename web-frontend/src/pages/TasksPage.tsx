import React, { useEffect, useState } from 'react'
import {
  RefreshCw,
  RotateCcw,
  Trash2,
  X,
  CheckCircle2,
  Clock,
  AlertCircle,
  Loader2,
  Radio,
  CheckSquare,
  Square,
} from 'lucide-react'
import { api, getCachedTasks, setCachedTasks } from '../api/client'
import PaginationBar from '../components/PaginationBar'

interface Props {
  onToast: (msg: string, type?: 'success' | 'error' | 'info') => void
}

const FILTERS = [
  { key: 'all', label: '全部' },
  { key: 'run', label: '进行中' },
  { key: 'retry', label: '待重试' },
  { key: 'done', label: '已完成' },
  { key: 'fail', label: '已失败' },
]

const CAT_BADGE: Record<string, { label: string; cls: string }> = {
  run: { label: '进行中', cls: 'bg-sky-50 text-sky-700 border-sky-200' },
  retry: { label: '待重试', cls: 'bg-amber-50 text-amber-700 border-amber-200' },
  done: { label: '已完成', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' },
  fail: { label: '已失败', cls: 'bg-rose-50 text-rose-700 border-rose-200' },
}

const LIST_PAGE_SIZE = 15

export default function TasksPage({ onToast }: Props) {
  const initialCache = getCachedTasks()

  const [filter, setFilter] = useState('all')
  const [page, setPage] = useState(1)
  const [queueData, setQueueData] = useState<any>(initialCache)
  const [loading, setLoading] = useState(!initialCache)
  const [sseConnected, setSseConnected] = useState(false)

  // Batch selection (for persisted 'group' tasks)
  const [selectedGroups, setSelectedGroups] = useState<Set<string>>(new Set())
  const [batchBusy, setBatchBusy] = useState(false)

  // Detail modal state
  const [detailTarget, setDetailTarget] = useState<{ kind: string; id: string } | null>(null)
  const [detailData, setDetailData] = useState<any>(null)
  const [detailMode, setDetailMode] = useState<'all' | 'failed'>('all')
  const [detailPage, setDetailPage] = useState(1)
  const [detailLoading, setDetailLoading] = useState(false)
  const [retryingId, setRetryingId] = useState<string | null>(null)

  const fetchQueue = async () => {
    setLoading(true)
    try {
      const res = await api.listTasks('all', 200)
      setCachedTasks(res)
      setQueueData(res)
    } catch (err: any) {
      onToast(err?.message || '加载任务队列失败', 'error')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    fetchQueue()
    const es = new EventSource('/api/v1/events/stream', { withCredentials: true })
    es.onopen = () => setSseConnected(true)
    es.onerror = () => setSseConnected(false)
    es.addEventListener('tasks', (ev: MessageEvent) => {
      try {
        const parsed = JSON.parse(ev.data)
        setCachedTasks(parsed)
        setQueueData(parsed)
        setLoading(false)
        setSseConnected(true)
      } catch {}
    })
    return () => es.close()
  }, [])

  const allTasks = queueData?.tasks || []
  const visibleTasks = filter === 'all' ? allTasks : allTasks.filter((t: any) => t.category === filter)
  const counts = queueData?.counts || { all: 0, run: 0, retry: 0, done: 0, fail: 0 }

  const totalPages = Math.max(1, Math.ceil(visibleTasks.length / LIST_PAGE_SIZE))
  const safePage = Math.min(page, totalPages)
  const pageTasks = visibleTasks.slice((safePage - 1) * LIST_PAGE_SIZE, safePage * LIST_PAGE_SIZE)

  useEffect(() => {
    if (page > totalPages) {
      setPage(totalPages)
    }
  }, [page, totalPages])

  const selectableGroupIds: string[] = pageTasks
    .filter((t: any) => t.kind === 'group')
    .map((t: any) => t.id)
  const allPageSelected =
    selectableGroupIds.length > 0 && selectableGroupIds.every((id) => selectedGroups.has(id))
  const selectedCount = selectedGroups.size

  const toggleGroupSelect = (gid: string) => {
    setSelectedGroups((prev) => {
      const next = new Set(prev)
      if (next.has(gid)) {
        next.delete(gid)
      } else {
        next.add(gid)
      }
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
    setDetailLoading(true)
    try {
      const res =
        kind === 'live'
          ? await api.getLiveTask(id)
          : await api.getGroupDetail(id, targetPage, mode)
      setDetailData(res)
    } catch (err: any) {
      onToast(err?.message || '获取任务明细失败', 'error')
    } finally {
      setDetailLoading(false)
    }
  }

  const openDetail = (task: any) => {
    setDetailTarget({ kind: task.kind, id: task.id })
    const defaultMode = task.category === 'retry' || task.category === 'fail' ? 'failed' : 'all'
    setDetailMode(defaultMode)
    setDetailPage(1)
    setDetailData(null)
    loadDetail(task.kind, task.id, 1, defaultMode)
  }

  const handleRetryGroup = async (groupId: string) => {
    setRetryingId(groupId)
    try {
      const res = await api.retryGroup(groupId)
      onToast(res.message || (res.ok ? '已触发立即重试' : '重试失败'), res.ok ? 'success' : 'error')
      fetchQueue()
      if (detailTarget?.id === groupId) {
        loadDetail('group', groupId, detailPage, detailMode)
      }
    } catch (err: any) {
      onToast(err?.message || '触发重试失败', 'error')
    } finally {
      setRetryingId(null)
    }
  }

  const handleDeleteGroup = async (groupId: string) => {
    if (!window.confirm('确认删除该任务记录？（不会删除网盘已下载文件）')) return
    try {
      await api.deleteGroup(groupId)
      onToast('已删除任务记录', 'success')
      setSelectedGroups((prev) => {
        const next = new Set(prev)
        next.delete(groupId)
        return next
      })
      if (detailTarget?.id === groupId) {
        setDetailTarget(null)
        setDetailData(null)
      }
      fetchQueue()
    } catch (err: any) {
      onToast(err?.message || '删除失败', 'error')
    }
  }

  const handleBatchRetry = async () => {
    const ids = Array.from(selectedGroups)
    if (ids.length === 0) return
    if (!window.confirm(`确认对选中的 ${ids.length} 个任务组触发立即重试？`)) return
    setBatchBusy(true)
    try {
      const res = await api.batchRetryGroups(ids)
      const msg =
        res.failed > 0
          ? `批量重试完成：已触发 ${res.retried} 组，跳过/失败 ${res.failed} 组`
          : `已成功为 ${res.retried} 个任务组触发立即重试`
      onToast(msg, res.failed > 0 ? 'info' : 'success')
      setSelectedGroups(new Set())
      fetchQueue()
    } catch (err: any) {
      onToast(err?.message || '批量重试失败', 'error')
    } finally {
      setBatchBusy(false)
    }
  }

  const handleBatchDelete = async () => {
    const ids = Array.from(selectedGroups)
    if (ids.length === 0) return
    if (!window.confirm(`确认批量删除选中的 ${ids.length} 个任务组记录？（不会删除网盘已下载文件）`)) return
    setBatchBusy(true)
    try {
      const res = await api.batchDeleteGroups(ids)
      onToast(`已批量删除 ${res.deleted} 条任务组记录`, 'success')
      setSelectedGroups(new Set())
      fetchQueue()
    } catch (err: any) {
      onToast(err?.message || '批量删除失败', 'error')
    } finally {
      setBatchBusy(false)
    }
  }

  const handleClearCategory = async (cat: 'done' | 'fail') => {
    const label = cat === 'done' ? '已完成' : '已失败'
    if (!window.confirm(`确认清空所有「${label}」任务记录？（不影响网盘文件）`)) return
    try {
      const res = await api.clearGroups(cat)
      onToast(`已清空 ${res.removed} 条${label}记录`, 'success')
      setSelectedGroups(new Set())
      fetchQueue()
    } catch (err: any) {
      onToast(err?.message || '清空失败', 'error')
    }
  }

  const batchControlsSlot = (
    <div className="flex flex-wrap items-center gap-2">
      {selectableGroupIds.length > 0 && (
        <button
          type="button"
          onClick={toggleSelectAllPage}
          disabled={batchBusy}
          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 font-medium"
        >
          {allPageSelected ? (
            <CheckSquare className="w-3.5 h-3.5 text-indigo-600" />
          ) : (
            <Square className="w-3.5 h-3.5 text-slate-400" />
          )}
          <span>{allPageSelected ? '取消全选本页' : '全选本页'}</span>
        </button>
      )}
      {selectedCount > 0 ? (
        <>
          <span className="text-indigo-700 font-semibold">已选 {selectedCount} 组</span>
          <button
            type="button"
            disabled={batchBusy}
            onClick={handleBatchRetry}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 disabled:opacity-50 font-medium"
          >
            {batchBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <RotateCcw className="w-3 h-3" />}
            批量立即重试
          </button>
          <button
            type="button"
            disabled={batchBusy}
            onClick={handleBatchDelete}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-rose-600 text-white hover:bg-rose-700 disabled:opacity-50 font-medium"
          >
            <Trash2 className="w-3 h-3" />
            批量删除记录
          </button>
          <button
            type="button"
            disabled={batchBusy}
            onClick={() => setSelectedGroups(new Set())}
            className="px-2 py-1.5 rounded-lg text-slate-500 hover:bg-slate-100"
          >
            取消
          </button>
        </>
      ) : (
        <span className="text-slate-500">
          当前筛选共 {visibleTasks.length} 条 · 第 {safePage} / {totalPages} 页
        </span>
      )}
    </div>
  )

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-lg sm:text-xl font-bold text-slate-900 flex items-center gap-2">
            统一任务队列
            <span
              className={`inline-flex items-center gap-1 text-[11px] font-medium px-2 py-0.5 rounded-full ${
                sseConnected ? 'bg-emerald-50 text-emerald-700' : 'bg-slate-100 text-slate-500'
              }`}
            >
              <Radio className={`w-3 h-3 ${sseConnected ? 'animate-pulse' : ''}`} />
              {sseConnected ? '实时同步' : '重连中'}
            </span>
          </h2>
          <p className="text-xs text-slate-500 mt-0.5">
            自动重试：{queueData?.auto_retry_enabled ? `已开启（上限 ${queueData.retry_max_wait_label}）` : '已关闭（可勾选批量重试或点进详情）'}
          </p>
        </div>

        <div className="flex items-center gap-2">
          {(filter === 'done' || filter === 'fail') && counts[filter] > 0 && (
            <button
              onClick={() => handleClearCategory(filter)}
              className="px-3 py-2 rounded-xl bg-rose-50 text-rose-700 hover:bg-rose-100 text-xs font-medium flex items-center gap-1"
            >
              <Trash2 className="w-3.5 h-3.5" />
              清空{filter === 'done' ? '已完成' : '已失败'}
            </button>
          )}
          <button
            onClick={fetchQueue}
            disabled={loading}
            className="px-3 py-2 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 text-xs font-medium flex items-center gap-1.5"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            刷新
          </button>
        </div>
      </div>

      {/* 5 状态筛选栏（手机可横向滚动） */}
      <div className="flex items-center gap-2 overflow-x-auto pb-1 no-scrollbar">
        {FILTERS.map((f) => {
          const active = filter === f.key
          return (
            <button
              key={f.key}
              onClick={() => {
                setFilter(f.key)
                setPage(1)
                setSelectedGroups(new Set())
              }}
              className={`shrink-0 px-3.5 py-2 rounded-xl text-xs font-medium border transition flex items-center gap-1.5 ${
                active
                  ? 'bg-indigo-600 text-white border-indigo-600 shadow-xs'
                  : 'bg-white text-slate-600 border-slate-200 hover:bg-slate-50'
              }`}
            >
              <span>{f.label}</span>
              <span
                className={`px-1.5 py-0.2 rounded-full text-[11px] ${
                  active ? 'bg-white/20 text-white' : 'bg-slate-100 text-slate-600'
                }`}
              >
                {counts[f.key] ?? 0}
              </span>
            </button>
          )
        })}
      </div>

      {/* 顶部固定：批量操作 + 翻页栏 */}
      {visibleTasks.length > 0 && (
        <PaginationBar
          position="top"
          page={safePage}
          totalPages={totalPages}
          totalCount={visibleTasks.length}
          loading={loading}
          onPageChange={(p) => setPage(p)}
          leftSlot={batchControlsSlot}
        />
      )}

      {/* 任务卡片列表 */}
      {loading && !queueData ? (
        <div className="bg-white rounded-2xl border border-indigo-200/80 p-10 flex flex-col items-center justify-center text-center gap-3 shadow-xs">
          <div className="w-12 h-12 rounded-full bg-indigo-50 flex items-center justify-center">
            <Loader2 className="w-7 h-7 animate-spin text-indigo-600" />
          </div>
          <div className="text-base font-bold text-slate-900">正在加载统一任务队列…</div>
          <p className="text-xs sm:text-sm text-slate-500">正在同步进行中任务与历史批次记录，请稍候</p>
        </div>
      ) : visibleTasks.length === 0 ? (
        <div className="bg-white rounded-2xl border border-slate-200/80 p-10 text-center text-sm text-slate-400">
          当前筛选下暂无任务记录
        </div>
      ) : (
        <div className="space-y-2.5">
          {pageTasks.map((t: any) => {
            const badge = CAT_BADGE[t.category] || CAT_BADGE.done
            const pct = t.total > 0 ? Math.round((t.success / t.total) * 100) : 0
            const isSelectable = t.kind === 'group'
            const isSelected = isSelectable && selectedGroups.has(t.id)

            return (
              <div
                key={`${t.kind}-${t.id}`}
                onClick={() => openDetail(t)}
                className={`cursor-pointer rounded-2xl border p-4 shadow-xs transition active:scale-[0.995] ${
                  isSelected
                    ? 'bg-indigo-50/50 border-indigo-300'
                    : 'bg-white border-slate-200/80 hover:border-indigo-300'
                }`}
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="flex items-start gap-2.5 min-w-0 flex-1">
                    {isSelectable && (
                      <button
                        type="button"
                        onClick={(e) => {
                          e.stopPropagation()
                          toggleGroupSelect(t.id)
                        }}
                        className="mt-0.5 p-0.5 rounded text-slate-400 hover:text-indigo-600 shrink-0"
                        aria-label={`选择任务组 ${t.title}`}
                      >
                        {isSelected ? (
                          <CheckSquare className="w-4 h-4 text-indigo-600" />
                        ) : (
                          <Square className="w-4 h-4" />
                        )}
                      </button>
                    )}
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className={`text-[11px] font-medium px-2 py-0.5 rounded-full border ${badge.cls}`}>
                          {badge.label}
                        </span>
                        <span className="text-sm font-semibold text-slate-900 truncate">{t.title}</span>
                      </div>
                      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500">
                        <span>成功 {t.success}/{t.total}</span>
                        <span>第 {t.attempt} 次尝试</span>
                        {t.stage && t.kind === 'live' && <span className="text-sky-600">{t.stage}</span>}
                        {t.next_retry_text && <span className="text-amber-600">下次重试：{t.next_retry_text}</span>}
                        <span>{t.created_text}</span>
                      </div>
                    </div>
                  </div>
                  <div className="text-right shrink-0">
                    <div className="text-sm font-bold text-slate-800">{pct}%</div>
                  </div>
                </div>
                <div className="w-full h-1.5 bg-slate-100 rounded-full overflow-hidden mt-3">
                  <div
                    className={`h-full rounded-full transition-all ${
                      t.category === 'fail'
                        ? 'bg-rose-500'
                        : t.category === 'retry'
                        ? 'bg-amber-500'
                        : t.category === 'run'
                        ? 'bg-sky-500'
                        : 'bg-emerald-500'
                    }`}
                    style={{ width: `${Math.max(pct, t.category === 'run' ? 8 : 0)}%` }}
                  />
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* 底部固定：翻页栏 */}
      {visibleTasks.length > 0 && (totalPages > 1 || selectedCount > 0) && (
        <PaginationBar
          position="bottom"
          page={safePage}
          totalPages={totalPages}
          totalCount={visibleTasks.length}
          loading={loading}
          onPageChange={(p) => setPage(p)}
          leftSlot={selectedCount > 0 ? batchControlsSlot : undefined}
        />
      )}

      {/* 任务明细抽屉 / 弹窗 */}
      {detailTarget && (
        <div className="fixed inset-0 z-50 bg-slate-900/50 backdrop-blur-xs flex items-end sm:items-center justify-center sm:p-4">
          <div className="bg-white w-full sm:max-w-2xl max-h-[88vh] rounded-t-3xl sm:rounded-2xl shadow-2xl flex flex-col overflow-hidden">
            <div className="px-5 py-4 border-b border-slate-100 flex items-center justify-between gap-2">
              <div className="min-w-0">
                <h3 className="text-base font-bold text-slate-900 truncate">
                  {detailData?.display_name || detailData?.title || '任务明细'}
                </h3>
                {detailData?.save_path && (
                  <p className="text-[11px] text-slate-500 font-mono truncate mt-0.5">{detailData.save_path}</p>
                )}
              </div>
              <button
                onClick={() => {
                  setDetailTarget(null)
                  setDetailData(null)
                }}
                className="p-2 rounded-xl text-slate-400 hover:text-slate-700 hover:bg-slate-100"
              >
                <X className="w-5 h-5" />
              </button>
            </div>

            <div className="p-5 overflow-y-auto flex-1 space-y-4">
              {detailLoading && !detailData ? (
                <div className="py-12 flex flex-col items-center justify-center gap-3 text-center">
                  <Loader2 className="w-8 h-8 animate-spin text-indigo-600" />
                  <div className="text-sm font-medium text-slate-700">正在加载任务明细…</div>
                </div>
              ) : detailData ? (
                <>
                  {detailData.kind === 'group' && (
                    <div className="flex flex-wrap items-center justify-between gap-2 text-xs bg-slate-50 rounded-xl p-3 border border-slate-100">
                      <div className="space-y-1">
                        <div>
                          成功 <b className="text-emerald-600">{detailData.summary.success}</b> · 待重试{' '}
                          <b className="text-amber-600">{detailData.summary.failed}</b> · 已失败{' '}
                          <b className="text-rose-600">{detailData.summary.dead}</b> · 共 <b>{detailData.summary.total}</b>
                        </div>
                        <div className="text-slate-500">
                          第 {detailData.attempt} 次尝试
                          {detailData.next_retry_text ? ` · ${detailData.next_retry_text}` : ''}
                        </div>
                      </div>
                      <div className="flex items-center gap-2">
                        <button
                          onClick={() => {
                            const nextMode = detailMode === 'failed' ? 'all' : 'failed'
                            setDetailMode(nextMode)
                            setDetailPage(1)
                            loadDetail('group', detailTarget.id, 1, nextMode)
                          }}
                          className="px-2.5 py-1.5 rounded-lg bg-white border border-slate-200 text-slate-700 hover:bg-slate-100"
                        >
                          {detailMode === 'failed' ? '显示全部' : '只看未完成'}
                        </button>
                        {(detailData.summary.failed > 0 || detailData.summary.dead > 0) && (
                          <button
                            onClick={() => handleRetryGroup(detailData.group_id)}
                            disabled={retryingId === detailData.group_id}
                            className="px-3 py-1.5 rounded-lg bg-indigo-600 text-white hover:bg-indigo-700 flex items-center gap-1 disabled:opacity-60"
                          >
                            {retryingId === detailData.group_id ? (
                              <Loader2 className="w-3.5 h-3.5 animate-spin" />
                            ) : (
                              <RotateCcw className="w-3.5 h-3.5" />
                            )}
                            立即重试
                          </button>
                        )}
                        <button
                          onClick={() => handleDeleteGroup(detailData.group_id)}
                          className="p-1.5 rounded-lg text-rose-600 hover:bg-rose-50"
                          title="删除记录"
                        >
                          <Trash2 className="w-4 h-4" />
                        </button>
                      </div>
                    </div>
                  )}

                  {/* 明细顶部翻页栏 */}
                  {detailData.kind === 'group' && detailData.total_pages > 1 && (
                    <PaginationBar
                      position="inline"
                      page={detailData.page}
                      totalPages={detailData.total_pages}
                      loading={detailLoading}
                      onPageChange={(p) => {
                        setDetailPage(p)
                        loadDetail('group', detailTarget.id, p, detailMode)
                      }}
                    />
                  )}

                  {/* 逐条磁力明细 */}
                  <div className="divide-y divide-slate-100 border border-slate-100 rounded-xl">
                    {(detailData.items || []).map((it: any) => (
                      <div key={it.index} className="p-3 flex items-start justify-between gap-3 text-xs">
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-1.5">
                            {it.status === 'success' ? (
                              <CheckCircle2 className="w-4 h-4 text-emerald-500 shrink-0" />
                            ) : it.status === 'failed' || it.status === 'dead' ? (
                              <AlertCircle className="w-4 h-4 text-rose-500 shrink-0" />
                            ) : (
                              <Clock className="w-4 h-4 text-sky-500 shrink-0" />
                            )}
                            <span className="font-medium text-slate-800 break-all">{it.name}</span>
                          </div>
                          {(it.magnet || it.link) && (
                            <div className="text-[11px] text-slate-400 font-mono truncate mt-0.5 pl-5.5">
                              {it.magnet || it.link}
                            </div>
                          )}
                        </div>
                        <div className="shrink-0 text-right text-[11px] text-slate-500">
                          {detailData.kind === 'live' ? (
                            <span>{it.percent ?? 0}%</span>
                          ) : (
                            <span>第 {it.attempt} 次</span>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>

                  {/* 明细底部翻页栏 */}
                  {detailData.kind === 'group' && detailData.total_pages > 1 && (
                    <PaginationBar
                      position="inline"
                      page={detailData.page}
                      totalPages={detailData.total_pages}
                      loading={detailLoading}
                      onPageChange={(p) => {
                        setDetailPage(p)
                        loadDetail('group', detailTarget.id, p, detailMode)
                      }}
                    />
                  )}
                </>
              ) : null}
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
