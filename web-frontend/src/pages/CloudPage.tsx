import React, { useEffect, useState } from 'react'
import { Cloud, Trash2, CheckCircle2, AlertCircle, Clock, Loader2, CheckSquare, Square } from 'lucide-react'
import {
  api,
  clearCloudClientCache,
  getCachedCloudPage,
  getLastCloudPage,
  setCachedCloudPage,
} from '../api/client'
import RefreshControlBar from '../components/RefreshControlBar'
import PaginationBar from '../components/PaginationBar'

interface Props {
  onToast: (msg: string, type?: 'success' | 'error' | 'info') => void
}

export default function CloudPage({ onToast }: Props) {
  const initialPage = getLastCloudPage()
  const initialCache = getCachedCloudPage(initialPage)

  const [page, setPage] = useState(initialPage)
  const [data, setData] = useState<any>(initialCache)
  const [loading, setLoading] = useState(!initialCache)
  const [loadingPage, setLoadingPage] = useState<number>(initialPage)
  const [busyHash, setBusyHash] = useState<string | null>(null)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [batchBusy, setBatchBusy] = useState(false)

  const load = async (targetPage = page, force = false) => {
    // 非强制刷新且前端内存已缓存该页时，0ms 秒切不发请求
    if (!force) {
      const mem = getCachedCloudPage(targetPage)
      if (mem) {
        setData(mem)
        setPage(mem.page || targetPage)
        setSelected(new Set())
        setLoading(false)
        return
      }
    }

    setLoadingPage(targetPage)
    setLoading(true)
    try {
      const res = await api.cloudTasks(targetPage, force)
      const resolvedPage = res.page || targetPage
      if (res.ok) {
        setCachedCloudPage(resolvedPage, res)
      }
      setData(res)
      setPage(resolvedPage)
      setSelected(new Set())
    } catch (err: any) {
      onToast(err?.message || '获取 115 云端任务失败', 'error')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (!getCachedCloudPage(initialPage)) {
      load(initialPage, false)
    }
  }, [])

  const tasks: any[] = data?.tasks || []
  const selectableHashes: string[] = tasks.map((t) => t.info_hash).filter(Boolean)
  const allSelected = selectableHashes.length > 0 && selectableHashes.every((h) => selected.has(h))
  const selectedCount = selected.size

  const toggleSelect = (infoHash: string) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(infoHash)) {
        next.delete(infoHash)
      } else {
        next.add(infoHash)
      }
      return next
    })
  }

  const toggleSelectAll = () => {
    if (allSelected) {
      setSelected(new Set())
    } else {
      setSelected(new Set(selectableHashes))
    }
  }

  const handleDelete = async (infoHash: string, name: string, deleteSource: boolean) => {
    const tip = deleteSource
      ? `确定删除云端任务「${name}」并同时删除网盘源文件吗？`
      : `确定仅移除云端任务记录「${name}」？（保留已下载文件）`
    if (!window.confirm(tip)) return
    setBusyHash(infoHash)
    try {
      const res = await api.deleteCloudTask(infoHash, deleteSource)
      onToast(res.ok ? '已删除云端任务' : '删除失败', res.ok ? 'success' : 'error')
      clearCloudClientCache()
      load(page, true)
    } catch (err: any) {
      onToast(err?.message || '删除失败', 'error')
    } finally {
      setBusyHash(null)
    }
  }

  const handleBatchDelete = async (deleteSource: boolean) => {
    const hashes = Array.from(selected)
    if (hashes.length === 0) return
    const tip = deleteSource
      ? `确定批量删除选中的 ${hashes.length} 条云端任务，并【同时删除网盘源文件】吗？此操作不可恢复！`
      : `确定批量仅移除选中的 ${hashes.length} 条云端任务记录吗？（保留网盘源文件）`
    if (!window.confirm(tip)) return

    setBatchBusy(true)
    try {
      const res = await api.batchDeleteCloudTasks(hashes, deleteSource)
      const msg =
        res.failed > 0
          ? `批量删除完成：成功 ${res.deleted} 条，失败 ${res.failed} 条`
          : `已成功批量删除 ${res.deleted} 条云端任务`
      onToast(msg, res.failed > 0 ? 'info' : 'success')
      clearCloudClientCache()
      setSelected(new Set())
      load(page, true)
    } catch (err: any) {
      onToast(err?.message || '批量删除失败', 'error')
    } finally {
      setBatchBusy(false)
    }
  }

  const handleClear = async (flag: 1 | 2 | 4) => {
    const labels: Record<number, string> = { 4: '已完成任务记录', 2: '失败任务', 1: '全部云端任务记录（不删源文件）' }
    if (!window.confirm(`确认清空 115 云端「${labels[flag]}」？`)) return
    try {
      const res = await api.clearCloudTasks(flag)
      onToast(res.ok ? `已清空 ${labels[flag]}` : '清空失败', res.ok ? 'success' : 'error')
      clearCloudClientCache()
      setSelected(new Set())
      load(1, true)
    } catch (err: any) {
      onToast(err?.message || '清空失败', 'error')
    }
  }

  const batchControlsSlot = (
    <div className="flex flex-wrap items-center gap-2">
      {selectableHashes.length > 0 && (
        <button
          type="button"
          onClick={toggleSelectAll}
          disabled={batchBusy}
          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 font-medium"
        >
          {allSelected ? (
            <CheckSquare className="w-3.5 h-3.5 text-indigo-600" />
          ) : (
            <Square className="w-3.5 h-3.5 text-slate-400" />
          )}
          <span>{allSelected ? '取消全选' : '全选本页'}</span>
        </button>
      )}
      {selectedCount > 0 ? (
        <>
          <span className="text-indigo-700 font-semibold">已选 {selectedCount} 条</span>
          <button
            type="button"
            disabled={batchBusy}
            onClick={() => handleBatchDelete(false)}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-slate-800 text-white hover:bg-slate-900 disabled:opacity-50 font-medium"
          >
            {batchBusy && <Loader2 className="w-3 h-3 animate-spin" />}
            批量仅删记录
          </button>
          <button
            type="button"
            disabled={batchBusy}
            onClick={() => handleBatchDelete(true)}
            className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-rose-600 text-white hover:bg-rose-700 disabled:opacity-50 font-medium"
          >
            {batchBusy ? <Loader2 className="w-3 h-3 animate-spin" /> : <Trash2 className="w-3 h-3" />}
            批量删含源文件
          </button>
          <button
            type="button"
            disabled={batchBusy}
            onClick={() => setSelected(new Set())}
            className="px-2 py-1.5 rounded-lg text-slate-500 hover:bg-slate-100"
          >
            取消
          </button>
        </>
      ) : (
        <span className="text-slate-500">
          共 {data?.total_count ?? 0} 条 · 第 {page} / {data?.page_count ?? 1} 页
        </span>
      )}
    </div>
  )

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-lg sm:text-xl font-bold text-slate-900 flex items-center gap-2">
            <Cloud className="w-5 h-5 text-sky-500" />
            115 官方云端离线任务
          </h2>
          <p className="text-xs text-slate-500 mt-0.5">
            总计 {data?.total_count ?? 0} 条 · 第 {data?.page ?? page} / {data?.page_count ?? 1} 页 · 支持勾选批量删除
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={() => handleClear(4)}
            className="px-3 py-1.5 rounded-xl bg-emerald-50 text-emerald-700 hover:bg-emerald-100 text-xs font-medium"
          >
            清空已完成
          </button>
          <button
            onClick={() => handleClear(2)}
            className="px-3 py-1.5 rounded-xl bg-amber-50 text-amber-700 hover:bg-amber-100 text-xs font-medium"
          >
            清空失败
          </button>
          <button
            onClick={() => handleClear(1)}
            className="px-3 py-1.5 rounded-xl bg-rose-50 text-rose-700 hover:bg-rose-100 text-xs font-medium"
          >
            清空全部记录
          </button>
        </div>
      </div>

      {/* 缓存更新时间与自定义刷新间隔控制条 */}
      <RefreshControlBar
        storageKey="tg115_refresh_cloud"
        defaultIntervalSec={60}
        updatedText={data?.updated_text}
        cached={data?.cached}
        loading={loading}
        onForceRefresh={() => load(page, true)}
      />

      {data && !data.ok && (
        <div className="bg-amber-50 border border-amber-200 text-amber-800 rounded-2xl p-4 text-xs">
          {data.error || '无法连接 115 云端任务接口，请检查 115 授权状态。'}
        </div>
      )}

      {/* 顶部固定：批量操作 + 翻页栏 */}
      {data && (
        <PaginationBar
          position="top"
          page={page}
          totalPages={data?.page_count || 1}
          totalCount={data?.total_count}
          loading={loading}
          onPageChange={(p) => load(p, false)}
          leftSlot={batchControlsSlot}
        />
      )}

      {/* 已有数据时刷新或翻页的醒目加载条 */}
      {data && loading && (
        <div className="bg-indigo-50 border border-indigo-200 text-indigo-800 rounded-2xl px-4 py-3 flex items-center gap-2.5 text-xs sm:text-sm font-medium shadow-xs">
          <Loader2 className="w-4 h-4 animate-spin text-indigo-600 shrink-0" />
          <span>正在从 115 加载第 {loadingPage} 页云端离线任务，请稍候…</span>
        </div>
      )}

      <div className="bg-white rounded-2xl border border-slate-200/80 shadow-xs overflow-hidden divide-y divide-slate-100">
        {loading && !data ? (
          <div className="p-10 sm:p-12 flex flex-col items-center justify-center text-center gap-3">
            <div className="w-12 h-12 rounded-full bg-sky-50 flex items-center justify-center">
              <Loader2 className="w-7 h-7 animate-spin text-sky-600" />
            </div>
            <div className="text-base font-bold text-slate-900">正在加载 115 云端离线任务…</div>
            <p className="text-xs sm:text-sm text-slate-500 max-w-md">
              正在请求 115 官方云端任务接口，加载完成后将自动缓存，后续来回切换页面秒开。
            </p>
          </div>
        ) : tasks.length === 0 ? (
          <div className="p-10 text-center text-sm text-slate-400">当前页没有任何云端离线任务</div>
        ) : (
          tasks.map((t: any) => {
            const isSelected = Boolean(t.info_hash && selected.has(t.info_hash))
            return (
              <div
                key={t.info_hash || t.name}
                className={`p-4 flex flex-col sm:flex-row sm:items-center justify-between gap-3 transition ${
                  isSelected ? 'bg-indigo-50/50' : 'hover:bg-slate-50/60'
                }`}
              >
                <div className="flex items-start gap-3 min-w-0 flex-1">
                  {t.info_hash && (
                    <button
                      type="button"
                      onClick={() => toggleSelect(t.info_hash)}
                      className="mt-0.5 p-0.5 rounded text-slate-400 hover:text-indigo-600 shrink-0"
                      aria-label={`选择 ${t.name}`}
                    >
                      {isSelected ? (
                        <CheckSquare className="w-4 h-4 text-indigo-600" />
                      ) : (
                        <Square className="w-4 h-4" />
                      )}
                    </button>
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      {t.status === 2 || t.percent === 100 ? (
                        <CheckCircle2 className="w-4 h-4 text-emerald-500 shrink-0" />
                      ) : t.status === -1 ? (
                        <AlertCircle className="w-4 h-4 text-rose-500 shrink-0" />
                      ) : (
                        <Clock className="w-4 h-4 text-sky-500 shrink-0" />
                      )}
                      <span className="text-sm font-medium text-slate-900 break-all">{t.name}</span>
                    </div>
                    <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-slate-500 pl-6">
                      <span className="font-medium text-slate-700">{t.status_label}</span>
                      {t.info_hash && <span className="font-mono text-[11px]">{t.info_hash.slice(0, 14)}...</span>}
                      {t.add_time_text && <span>{t.add_time_text}</span>}
                    </div>
                  </div>
                </div>

                {t.info_hash && (
                  <div className="flex items-center gap-2 pl-7 sm:pl-0 shrink-0">
                    <button
                      disabled={busyHash === t.info_hash || batchBusy}
                      onClick={() => handleDelete(t.info_hash, t.name, false)}
                      className="px-2.5 py-1.5 rounded-lg border border-slate-200 text-slate-600 hover:bg-slate-50 text-xs disabled:opacity-50"
                    >
                      仅删记录
                    </button>
                    <button
                      disabled={busyHash === t.info_hash || batchBusy}
                      onClick={() => handleDelete(t.info_hash, t.name, true)}
                      className="px-2.5 py-1.5 rounded-lg bg-rose-50 text-rose-700 hover:bg-rose-100 text-xs inline-flex items-center gap-1 disabled:opacity-50"
                    >
                      <Trash2 className="w-3 h-3" />
                      含源文件
                    </button>
                  </div>
                )}
              </div>
            )
          })
        )}
      </div>

      {/* 底部固定：翻页栏 + 批量操作快捷提示 */}
      {data && ((data?.page_count || 1) > 1 || selectedCount > 0) && (
        <PaginationBar
          position="bottom"
          page={page}
          totalPages={data?.page_count || 1}
          totalCount={data?.total_count}
          loading={loading}
          onPageChange={(p) => load(p, false)}
          leftSlot={selectedCount > 0 ? batchControlsSlot : undefined}
        />
      )}
    </div>
  )
}
