import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  Trash2,
  CheckCircle2,
  AlertCircle,
  AlertTriangle,
  Clock,
  CheckSquare,
  Square,
  ListChecks,
  Search,
  X,
  ShieldCheck,
  RefreshCw,
  QrCode,
  Columns3,
  Cloud,
  FolderOpen,
} from 'lucide-react'
import { toast } from 'sonner'
import { motion } from 'motion/react'
import {
  api,
  clearCloudClientCache,
  getCachedCloudPage,
  getClientCacheEpoch,
  getCurrentAccountScope,
  getLastCloudPage,
  isKnownAccountScope,
  setCachedCloudPage,
  subscribeClientCacheEpoch,
  type ClearCloudFlag,
  type CloudTaskItem,
  type CloudTasksResponse,
} from '@shared/api/client'
import {
  scrollToSettingAnchor,
  type RouteTab,
  type SettingsSection,
} from '@shared/hooks/useUrlRouter'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { SegmentedControl } from '@shared/components/SegmentedControl'
import {
  getPrivacySafeErrorMessage,
  maskLink,
  maskResourceName,
  maskText,
  toastPrivacyError,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import { RefreshControlBar } from '../components/RefreshControlBar'
import { PaginationBar } from '../components/PaginationBar'
import { ColumnResizeHandle } from '../components/ColumnResizeHandle'
import { CloudFilesBrowser } from '../components/CloudFilesBrowser'
import { useColumnWidths, type ColumnWidthDef } from '../hooks/useColumnWidths'

export type CloudSubView = 'tasks' | 'files'

interface Props {
  onNavigate?: (tab: RouteTab, section?: SettingsSection) => void
  onTriggerQr?: () => void
  requestedView?: { view: CloudSubView; nonce: number } | null
}

function readCloudSubViewFromLocation(): CloudSubView {
  if (typeof window === 'undefined') return 'tasks'
  try {
    return new URLSearchParams(window.location.search).get('view') === 'files' ? 'files' : 'tasks'
  } catch {
    return 'tasks'
  }
}

function syncCloudSubViewToUrl(view: CloudSubView) {
  if (typeof window === 'undefined') return
  try {
    const url = new URL(window.location.href)
    url.searchParams.set('tab', 'cloud')
    if (view === 'files') {
      url.searchParams.set('view', 'files')
    } else {
      url.searchParams.delete('view')
      url.searchParams.delete('cid')
    }
    const nextHref = url.toString()
    if (nextHref !== window.location.href) {
      window.history.replaceState(window.history.state, '', nextHref)
    }
  } catch {}
}

type CloudColKey = 'status' | 'name' | 'progress' | 'added'

const CLOUD_ACTION_COL_WIDTH = 196
const BATCH_SELECT_COL_WIDTH = 44

const CLOUD_COLUMNS: ReadonlyArray<ColumnWidthDef<CloudColKey>> = [
  { key: 'status', label: '状态', defaultWidth: 112, minWidth: 96, maxWidth: 184 },
  { key: 'name', label: '任务名称 / InfoHash', minWidth: 220, maxWidth: 820, flex: true },
  { key: 'progress', label: '进度', defaultWidth: 128, minWidth: 104, maxWidth: 240 },
  { key: 'added', label: '添加时间', defaultWidth: 144, minWidth: 116, maxWidth: 220 },
]

interface CloudConfirmAction {
  title: string
  description: string
  rawTarget?: string
  rawBatchTargets?: string[]
  consequences?: string[]
  confirmLabel: string
  confirmPhrase?: string
  tone: 'danger' | 'warning'
  run: () => Promise<void>
}

function getCloudStatusMeta(t: CloudTaskItem) {
  if (t.status === 2 || t.percent === 100) {
    return {
      rowClass: 'em-row-success',
      bg: 'var(--success-soft)',
      fg: 'var(--success)',
      border: 'var(--success-border)',
      bar: 'var(--accent)',
      icon: CheckCircle2,
    }
  }
  if (t.status === -1) {
    return {
      rowClass: 'em-row-danger',
      bg: 'var(--danger-soft)',
      fg: 'var(--danger)',
      border: 'var(--danger-border)',
      bar: 'var(--danger)',
      icon: AlertCircle,
    }
  }
  return {
    rowClass: 'em-row-info',
    bg: 'var(--info-soft)',
    fg: 'var(--info)',
    border: 'var(--info-border)',
    bar: 'var(--info)',
    icon: Clock,
  }
}

function CloudTableSkeleton() {
  return (
    <div className="p-4 space-y-2.5" aria-busy="true" aria-label="正在加载 115 云端离线任务">
      {[1, 2, 3, 4, 5].map((n) => (
        <div
          key={n}
          className="h-12 rounded-lg animate-pulse"
          style={{ backgroundColor: 'var(--bg-subtle)' }}
        />
      ))}
    </div>
  )
}

export default function CloudPage({ onNavigate, onTriggerQr, requestedView }: Props) {
  const { privacyMode } = usePrivacyMode()
  const [subView, setSubView] = useState<CloudSubView>(() =>
    requestedView?.view ?? readCloudSubViewFromLocation(),
  )
  const initialPage = getLastCloudPage()
  const initialCache = getCachedCloudPage(initialPage)

  const handleSubViewChange = (next: CloudSubView) => {
    setSubView(next)
    syncCloudSubViewToUrl(next)
  }

  useEffect(() => {
    if (!requestedView) return
    setSubView(requestedView.view)
    syncCloudSubViewToUrl(requestedView.view)
  }, [requestedView])

  useEffect(() => {
    const onPopState = () => {
      setSubView(readCloudSubViewFromLocation())
    }
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  const handleOpenExtractSettings = () => {
    onNavigate?.('settings', 'core')
    scrollToSettingAnchor('cloud-extract-cookie')
  }

  const [page, setPage] = useState(initialPage)
  const [data, setData] = useState<CloudTasksResponse | null>(initialCache)
  const [loading, setLoading] = useState(!initialCache)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [rateLimitNotice, setRateLimitNotice] = useState<string | null>(
    initialCache?.rate_limited ? initialCache.error || '115 云端接口触发限流，已保留上次缓存列表' : null,
  )
  const [busyHash, setBusyHash] = useState<string | null>(null)

  // Local 200ms debounced keyword search
  const [searchInput, setSearchInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')

  // Request sequence, account-cache epoch & verified scope guards prevent rapid page-turning or cross-account races
  const reqSeqRef = useRef(0)
  const knownEpochRef = useRef(getClientCacheEpoch())
  const knownScopeRef = useRef(getCurrentAccountScope())

  // On-demand batch mode (hidden by default for clean operational scanning)
  const [batchMode, setBatchMode] = useState(false)
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [batchBusy, setBatchBusy] = useState(false)

  // Unified structured DangerConfirmModal state
  const [confirmState, setConfirmState] = useState<CloudConfirmAction | null>(null)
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
  } = useColumnWidths<CloudColKey>({
    storageKey: 'em_cloud_col_widths_v1',
    columns: CLOUD_COLUMNS,
  })

  const cloudMinTableWidth = getMinTableWidth(
    CLOUD_ACTION_COL_WIDTH + (batchMode ? BATCH_SELECT_COL_WIDTH : 0),
  )

  useEffect(() => {
    const t = window.setTimeout(() => {
      setDebouncedQuery(searchInput.trim().toLowerCase())
    }, 200)
    return () => window.clearTimeout(t)
  }, [searchInput])

  // Immediately clear search input & debounced query on entering privacy mode (anti-side-channel)
  useEffect(() => {
    if (privacyMode) {
      setSearchInput('')
      setDebouncedQuery('')
    }
  }, [privacyMode])

  const resetStaleCloudView = () => {
    // P1-03A: Clear stale cloud state AND reset loading so invalidated in-flight requests never strand loading=true
    setData(null)
    setSelected(new Set())
    setConfirmState(null)
    setRateLimitNotice(null)
    setLoading(false)
  }

  const load = async (targetPage = page, force = false) => {
    const seq = ++reqSeqRef.current
    const startEpoch = getClientCacheEpoch()
    const startScope = getCurrentAccountScope()
    knownEpochRef.current = startEpoch
    knownScopeRef.current = startScope

    if (!force && isKnownAccountScope(startScope)) {
      const mem = getCachedCloudPage(targetPage, startScope)
      if (mem) {
        setData(mem)
        setPage(mem.page || targetPage)
        setSelected(new Set())
        setLoadError(null)
        setRateLimitNotice(mem.rate_limited ? mem.error || '115 接口限流，已沿用缓存' : null)
        setLoading(false)
        return
      }
    }

    setLoading(true)
    setLoadError(null)
    try {
      const res = await api.cloudTasks(targetPage, force)
      if (seq !== reqSeqRef.current) return
      const curEpoch = getClientCacheEpoch()
      const curScope = getCurrentAccountScope()
      // P1-03A: Reject response & wipe stale list/selection/confirm modal if epoch changed
      // OR scope changed (including initial unknown '' -> newly confirmed B!)
      if (startEpoch !== curEpoch || curScope !== startScope) {
        resetStaleCloudView()
        return
      }
      const resolvedPage = res.page || targetPage

      if (res.rate_limited) {
        setRateLimitNotice(
          res.error || '115 云端任务接口触发频率限制，已保留当前缓存列表，请等待片刻后再刷新。',
        )
        // Preserve existing cached list ONLY when current verified identity is still known
        if (isKnownAccountScope(curScope)) {
          setData((prev) => {
            if (prev && prev.tasks.length > 0 && (!res.tasks || res.tasks.length === 0)) {
              return { ...prev, cached: true, rate_limited: true, error: res.error }
            }
            return res
          })
        } else {
          setData(res)
          setSelected(new Set())
          setConfirmState(null)
        }
      } else {
        setRateLimitNotice(null)
        // P1-03A: Strictly require verified startScope === curScope === current verified UID before writing cache
        if (
          res.ok &&
          isKnownAccountScope(startScope) &&
          curScope === startScope &&
          curEpoch === startEpoch
        ) {
          setCachedCloudPage(resolvedPage, res, startEpoch, startScope)
        }
        setData(res)
        setPage(resolvedPage)
        setSelected(new Set())
      }
    } catch (err: any) {
      if (seq !== reqSeqRef.current) return
      const curEpoch = getClientCacheEpoch()
      const curScope = getCurrentAccountScope()
      // P1-03A: Error branch MUST also wipe stale view if epoch or account scope changed mid-flight!
      if (startEpoch !== curEpoch || curScope !== startScope) {
        resetStaleCloudView()
        return
      }
      const msg = err?.message || '获取 115 云端任务失败'
      setLoadError(msg)
      toastPrivacyError(err, '获取 115 云端任务失败')
    } finally {
      if (seq === reqSeqRef.current) {
        setLoading(false)
      }
    }
  }

  const subViewRef = useRef(subView)
  subViewRef.current = subView

  // P1-03A: Immediately wipe stale cloud list, selection & confirm modal whenever global account scope/epoch changes
  useEffect(() => {
    return subscribeClientCacheEpoch(({ epoch, accountScope }) => {
      if (epoch === knownEpochRef.current && accountScope === knownScopeRef.current) return
      knownEpochRef.current = epoch
      knownScopeRef.current = accountScope
      reqSeqRef.current += 1
      resetStaleCloudView()
      setPage(1)
      if (subViewRef.current === 'tasks' && isKnownAccountScope(accountScope)) {
        void load(1, true)
      }
    })
  }, [])

  useEffect(() => {
    if (subView !== 'tasks') return
    const curEpoch = getClientCacheEpoch()
    const curScope = getCurrentAccountScope()
    if (curEpoch !== knownEpochRef.current || curScope !== knownScopeRef.current) {
      knownEpochRef.current = curEpoch
      knownScopeRef.current = curScope
      resetStaleCloudView()
      setPage(1)
      void load(1, true)
      return
    }
    if (!getCachedCloudPage(page) && !data) {
      void load(page, false)
    }
  }, [subView])

  const tasks = data?.tasks || []
  const visibleTasks = useMemo(() => {
    if (!debouncedQuery) return tasks
    return tasks.filter((t) => {
      if (privacyMode) {
        const maskedName = maskResourceName(t.name || '')
        const hay = `${maskedName} ${t.status_label || ''}`.toLowerCase()
        return hay.includes(debouncedQuery)
      }
      const hay = `${t.name || ''} ${t.info_hash || ''} ${t.status_label || ''}`.toLowerCase()
      return hay.includes(debouncedQuery)
    })
  }, [tasks, debouncedQuery, privacyMode])

  const selectableHashes = useMemo(
    () =>
      visibleTasks
        .map((t) => t.info_hash)
        .filter((h): h is string => Boolean(h)),
    [visibleTasks],
  )

  // Always prune selection to the currently visible filtered list (WYSIWYG batch delete safety)
  useEffect(() => {
    const visibleSet = new Set(selectableHashes)
    setSelected((prev) => {
      if (prev.size === 0) return prev
      let changed = false
      const next = new Set<string>()
      prev.forEach((h) => {
        if (visibleSet.has(h)) next.add(h)
        else changed = true
      })
      return changed ? next : prev
    })
  }, [selectableHashes])

  const allSelected = selectableHashes.length > 0 && selectableHashes.every((h) => selected.has(h))
  const selectedCount = selected.size
  const isSearchPending = searchInput.trim().toLowerCase() !== debouncedQuery

  const isSearchPendingRef = useRef(isSearchPending)
  isSearchPendingRef.current = isSearchPending
  const loadingRef = useRef(loading)
  loadingRef.current = loading
  const visibleSelectableSetRef = useRef<Set<string>>(new Set())
  visibleSelectableSetRef.current = new Set(selectableHashes)
  const selectedRef = useRef<Set<string>>(selected)
  selectedRef.current = selected

  const cloudUnavailable = Boolean(!data || (!data.ok && !data.rate_limited) || loadError)
  const clearActionsDisabled = cloudUnavailable || loading || batchBusy

  const toggleSelect = (infoHash: string) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(infoHash)) next.delete(infoHash)
      else next.add(infoHash)
      return next
    })
  }

  const toggleSelectAll = () => {
    if (isSearchPending || loading) return
    if (allSelected) setSelected(new Set())
    else setSelected(new Set(selectableHashes))
  }

  const requestDeleteSingle = (infoHash: string, name: string, deleteSource: boolean) => {
    setConfirmState({
      title: deleteSource ? '删除云端任务及网盘源文件' : '仅移除云端任务记录',
      description: deleteSource
        ? '此操作会同步永久删除 115 网盘中对应的已下载源文件，无法撤回。'
        : '仅从 115 离线任务列表移除记录，已下载至网盘的文件完整保留。',
      rawTarget: name,
      consequences: deleteSource
        ? ['移除 115 离线任务列表记录', '同步永久删除对应的 115 网盘源文件（不可逆）']
        : ['移除 115 离线任务列表记录', '保留网盘内全部已下载源文件'],
      confirmLabel: deleteSource ? '确认删除含源文件' : '确认仅删记录',
      tone: deleteSource ? 'danger' : 'warning',
      run: async () => {
        setBusyHash(infoHash)
        try {
          const res = await api.deleteCloudTask(infoHash, deleteSource)
          if (res.ok) toast.success(deleteSource ? '已删除任务及源文件' : '已移除任务记录')
          else toast.error('删除云端任务失败')
          clearCloudClientCache()
          await load(page, true)
        } finally {
          setBusyHash(null)
        }
      },
    })
  }

  const requestBatchDelete = (deleteSource: boolean) => {
    if (batchBusy || loading || isSearchPending) return
    // Strictly restrict batch delete to currently visible selected tasks
    const visibleSelectedTasks = visibleTasks.filter(
      (t) => Boolean(t.info_hash) && selected.has(t.info_hash!),
    )
    const hashes = visibleSelectedTasks.map((t) => t.info_hash!)
    if (hashes.length === 0) return
    const targetNames = visibleSelectedTasks.map((t) => t.name || t.info_hash!)
    setConfirmState({
      title: deleteSource
        ? `批量删除 ${hashes.length} 条任务及网盘源文件`
        : `批量移除 ${hashes.length} 条云端记录`,
      description: deleteSource
        ? `将永久删除当前列表中选中的 ${hashes.length} 条云端任务并一并删除对应的 115 网盘源文件！`
        : `将批量移除当前列表中选中的 ${hashes.length} 条云端记录，网盘源文件不受影响。`,
      rawBatchTargets: targetNames,
      consequences: deleteSource
        ? [`涉及 ${hashes.length} 条当前可见离线任务`, '同步永久删除对应网盘源文件（不可逆高危操作）']
        : [`涉及 ${hashes.length} 条当前可见离线任务记录`, '所有已下载源文件保持原样'],
      confirmLabel: deleteSource ? '确认批量删含源文件' : '确认批量仅删记录',
      confirmPhrase: deleteSource ? 'DELETE' : undefined,
      tone: deleteSource ? 'danger' : 'warning',
      run: async () => {
        // P1-02: Re-verify live visible intersection at confirm time (blocks stale snapshot deletion)
        if (isSearchPendingRef.current || loadingRef.current) {
          toast.warning('列表正在刷新或筛选尚未稳定，已取消删除，请重新确认')
          return
        }
        const liveVisible = visibleSelectableSetRef.current
        const liveSelected = selectedRef.current
        const liveVisibleSelected: string[] = []
        liveSelected.forEach((h) => {
          if (liveVisible.has(h)) liveVisibleSelected.push(h)
        })
        const stillMatchesAll =
          liveVisibleSelected.length === hashes.length &&
          hashes.every((h) => liveVisible.has(h) && liveSelected.has(h))
        if (!stillMatchesAll) {
          setSelected(new Set(liveVisibleSelected))
          toast.warning('当前可见筛选结果或选中范围已变化，已中止删除并更新选中集，请重新确认')
          return
        }

        setBatchBusy(true)
        try {
          const res = await api.batchDeleteCloudTasks(hashes, deleteSource)
          if (res.failed > 0) {
            toast.info(`批量删除完成：成功 ${res.deleted} 条，失败 ${res.failed} 条`)
          } else {
            toast.success(`已成功批量删除 ${res.deleted} 条云端任务`)
          }
          clearCloudClientCache()
          setSelected(new Set())
          await load(page, true)
        } finally {
          setBatchBusy(false)
        }
      },
    })
  }

  // Strictly safe ClearCloudFlag: 0 | 1 | 2 only
  const requestClear = (flag: ClearCloudFlag) => {
    if (clearActionsDisabled) return
    const meta: Record<
      ClearCloudFlag,
      { title: string; label: string; tone: 'warning' | 'danger'; desc: string; phrase?: string }
    > = {
      0: {
        title: '清空 115 云端已完成任务记录',
        label: '已完成记录（不删源文件）',
        tone: 'warning',
        desc: '仅清理 115 云端已完成状态的任务记录（flag=0），已下载到网盘的文件完全保留。',
      },
      2: {
        title: '清空 115 云端失败任务',
        label: '失败任务',
        tone: 'warning',
        desc: '移除 115 云端所有已失败的离线任务条目（flag=2）。',
      },
      1: {
        title: '清空 115 云端全部任务记录',
        label: '全部任务记录（不删源文件）',
        tone: 'danger',
        desc: '清空 115 离线列表中的全部任务记录（flag=1，仅删记录不删源文件）。请确认当前无正在下载中的重要任务。',
        phrase: 'CLEAR-ALL',
      },
    }
    const m = meta[flag]
    setConfirmState({
      title: m.title,
      description: m.desc,
      confirmLabel: `确认清空${flag === 0 ? '已完成' : flag === 2 ? '失败任务' : '全部记录'}`,
      confirmPhrase: m.phrase,
      tone: m.tone,
      run: async () => {
        const res = await api.clearCloudTasks(flag)
        if (res.ok) toast.success(`已清空 ${m.label}`)
        else toast.error('清空云端任务失败')
        clearCloudClientCache()
        setSelected(new Set())
        await load(1, true)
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
      toastPrivacyError(err, '操作失败')
    } finally {
      setConfirmBusy(false)
    }
  }

  const batchControlsSlot = (
    <div className="flex flex-wrap items-center gap-2">
      {batchMode && selectableHashes.length > 0 && (
        <button
          type="button"
          onClick={toggleSelectAll}
          disabled={batchBusy || loading || isSearchPending}
          className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs inline-flex items-center gap-1.5 disabled:opacity-50"
        >
          {allSelected ? (
            <CheckSquare className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
          ) : (
            <Square className="w-3.5 h-3.5" style={{ color: 'var(--text-muted)' }} />
          )}
          <span>{allSelected ? '取消全选' : '全选本页'}</span>
        </button>
      )}
      {batchMode && selectedCount > 0 ? (
        <>
          <span className="font-semibold tabular-nums" style={{ color: 'var(--accent-ink)' }}>
            已选 {selectedCount} 条
          </span>
          <button
            type="button"
            disabled={batchBusy || loading || isSearchPending}
            onClick={() => requestBatchDelete(false)}
            className="em-btn-secondary h-7 px-2.5 rounded-lg text-xs disabled:opacity-50"
          >
            批量仅删记录
          </button>
          <button
            type="button"
            disabled={batchBusy || loading || isSearchPending}
            onClick={() => requestBatchDelete(true)}
            className="h-7 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1 active:scale-[0.97] transition-transform disabled:opacity-50"
            style={{ backgroundColor: 'var(--danger-solid, var(--danger))', color: 'var(--danger-solid-fg, #FFFFFF)' }}
          >
            <Trash2 className="w-3 h-3" />
            批量删含源文件
          </button>
        </>
      ) : (
        <span className="tabular-nums" style={{ color: 'var(--text-secondary)' }}>
          共 {data?.total_count ?? 0} 条 · 第 {page} / {data?.page_count ?? 1} 页
          {debouncedQuery ? `（当前页匹配 ${visibleTasks.length} 条）` : ''}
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
      {/* Header + Sub-View Switcher (离线任务 | 网盘浏览与云解压) */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-3">
          <div>
            <h1 className="text-lg sm:text-xl font-semibold tracking-tight" style={{ color: 'var(--text-primary)' }}>
              {subView === 'files' ? '115 网盘浏览与云解压' : '115 云端离线任务'}
            </h1>
            <p className="text-xs mt-0.5 tabular-nums" style={{ color: 'var(--text-secondary)' }}>
              {subView === 'files'
                ? '官方 OpenAPI 浏览网盘目录，按需预览并云端在线解压 .zip / .rar / .7z'
                : `总计 ${data?.total_count ?? 0} 条 · 第 ${data?.page ?? page} / ${data?.page_count ?? 1} 页`}
            </p>
          </div>
          <div className="max-w-full overflow-x-auto no-scrollbar pb-0.5">
            <SegmentedControl<CloudSubView>
              ariaLabel="115 云端工作区视图切换"
              size="sm"
              value={subView}
              onChange={handleSubViewChange}
              options={[
                { value: 'tasks', label: '离线任务', icon: <Cloud className="w-3.5 h-3.5" /> },
                {
                  value: 'files',
                  label: '网盘浏览与云解压',
                  icon: <FolderOpen className="w-3.5 h-3.5" />,
                },
              ]}
            />
          </div>
        </div>

        {subView === 'tasks' && (
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={cloudUnavailable}
              onClick={() => {
                setBatchMode((v) => {
                  if (v) setSelected(new Set())
                  return !v
                })
              }}
              className="em-coarse-target h-8 px-3 rounded-lg text-xs font-medium inline-flex items-center gap-1.5 transition-[background-color,border-color,transform] active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
              style={{
                backgroundColor: batchMode ? 'var(--accent-soft)' : 'var(--bg-surface)',
                color: batchMode ? 'var(--accent-ink)' : 'var(--text-primary)',
                border: `1px solid ${batchMode ? 'var(--accent)' : 'var(--border-control)'}`,
              }}
            >
              <ListChecks className="w-3.5 h-3.5 shrink-0" />
              {batchMode ? '退出批量' : '批量选择'}
            </button>
            <button
              type="button"
              disabled={clearActionsDisabled}
              onClick={() => requestClear(0)}
              className="em-coarse-target h-8 px-2.5 rounded-lg text-xs font-medium transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
              style={{
                backgroundColor: 'var(--success-soft)',
                color: 'var(--success)',
                border: '1px solid var(--success-border)',
              }}
            >
              清空已完成
            </button>
            <button
              type="button"
              disabled={clearActionsDisabled}
              onClick={() => requestClear(2)}
              className="em-coarse-target h-8 px-2.5 rounded-lg text-xs font-medium transition-transform active:scale-[0.97] disabled:opacity-45 disabled:cursor-not-allowed"
              style={{
                backgroundColor: 'var(--warning-soft)',
                color: 'var(--warning)',
                border: '1px solid var(--warning-border)',
              }}
            >
              清空失败
            </button>
            <button
              type="button"
              disabled={clearActionsDisabled}
              onClick={() => requestClear(1)}
              className="em-btn-danger em-coarse-target h-8 px-2.5 rounded-lg text-xs disabled:opacity-45"
            >
              清空全部记录
            </button>
          </div>
        )}
      </div>

      {subView === 'files' ? (
        <CloudFilesBrowser
          onNavigate={onNavigate}
          onTriggerQr={onTriggerQr}
          onOpenExtractSettings={handleOpenExtractSettings}
        />
      ) : (
        <>

      {/* Permanent >=12px flag=0/1/2 Safety Guardrail Note + Local Search */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div
          className="flex items-start gap-2 text-xs leading-relaxed flex-1 min-w-[260px]"
          style={{ color: 'var(--text-secondary)' }}
        >
          <ShieldCheck className="w-4 h-4 shrink-0 mt-0.5" style={{ color: 'var(--accent)' }} />
          <span>
            安全护栏：上方 3 个清空按钮严格锁定安全参数 <code className="font-mono">flag=0/1/2</code>，<strong>仅清除离线列表记录，绝不删除 115 网盘内已下载源文件</strong>；如需同步删源文件，请仅对单条或勾选条目二次确认。
          </span>
        </div>

        <div className="flex items-center gap-2 w-full sm:w-auto shrink-0">
          <div className="relative flex-1 sm:flex-none sm:w-64">
            <Search
              className="w-3.5 h-3.5 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none"
              style={{ color: 'var(--text-muted)' }}
            />
            <input
              type="text"
              aria-label="在当前页按关键词筛选云端任务"
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
              placeholder="在当前页按名称或 InfoHash 筛选…"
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
                toast.success('已恢复 115 云端任务表格默认列宽')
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

      {/* Refresh Control Bar (Manual Default, Absolute Timestamp Countdown, 5s Cooldown) */}
      <RefreshControlBar
        storageKey="tg115_refresh_cloud"
        defaultIntervalSec={0}
        updatedText={data?.updated_text}
        cached={data?.cached}
        loading={loading}
        onForceRefresh={() => load(page, true)}
      />

      {/* Rate-Limited Amber Banner (preserves existing cached task list) */}
      {rateLimitNotice && (
        <div
          role="status"
          className="rounded-xl px-4 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs leading-relaxed"
          style={{
            backgroundColor: 'var(--warning-soft)',
            border: '1px solid var(--warning-border)',
            color: 'var(--warning)',
          }}
        >
          <div className="flex items-center gap-2 min-w-0">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <span>
              {getPrivacySafeErrorMessage(
                rateLimitNotice,
                '115 云端任务接口触发限流，当前已沿用上次缓存列表，建议稍后再刷新。',
                privacyMode,
              )}
            </span>
          </div>
          <span className="font-medium shrink-0">已保留缓存列表</span>
        </div>
      )}

      {/* Unauthorized or Hard Error Banner */}
      {(loadError || (data && !data.ok && !data.rate_limited)) && (
        <div
          role="alert"
          className="rounded-xl px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-xs leading-relaxed"
          style={{
            backgroundColor: 'var(--danger-soft)',
            border: '1px solid var(--danger-border)',
            color: 'var(--danger)',
          }}
        >
          <div className="flex items-start gap-2.5 min-w-0 flex-1">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <div className="space-y-0.5">
              <div className="font-semibold">无法获取 115 云端离线任务</div>
              <div style={{ color: 'var(--text-primary)' }}>
                {loadError
                  ? getPrivacySafeErrorMessage(
                      loadError,
                      '获取 115 云端任务失败，请检查网络连接后重试',
                      privacyMode,
                    )
                  : data?.error
                  ? getPrivacySafeErrorMessage(
                      data.error,
                      '无法获取 115 云端离线任务列表，请检查授权状态后重试',
                      privacyMode,
                    )
                  : '请检查 115 开放平台授权状态后重试。'}
              </div>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <button
              type="button"
              disabled={loading}
              onClick={() => void load(page, true)}
              className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
            >
              <RefreshCw
                data-loading-spinner={loading ? 'true' : undefined}
                className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`}
                style={{ color: 'var(--accent)' }}
              />
              立即重试
            </button>
            {(onTriggerQr || onNavigate) && (
              <button
                type="button"
                onClick={() => (onTriggerQr ? onTriggerQr() : onNavigate?.('dashboard'))}
                className="em-btn-secondary h-8 px-3 rounded-lg text-xs inline-flex items-center gap-1.5"
              >
                <QrCode className="w-3.5 h-3.5" style={{ color: 'var(--accent)' }} />
                去检查 115 授权
              </button>
            )}
          </div>
        </div>
      )}

      {/* Top Pagination + Batch Controls (Zero CLS: no dynamic loading banner above table) */}
      {data && (
        <PaginationBar
          position="top"
          page={page}
          totalPages={data.page_count || 1}
          totalCount={data.total_count}
          loading={loading}
          onPageChange={(p) => void load(p, false)}
          leftSlot={batchControlsSlot}
        />
      )}

      {/* High-Density Precision Row Table (Hide empty box when backend returned hard error) */}
      {(loading || !data || data.ok || visibleTasks.length > 0) && (
      <section
        className={`em-table-shell rounded-xl transition-opacity duration-150 ${
          loading && data ? 'opacity-75' : 'opacity-100'
        }`}
      >
        {loading && !data ? (
          <CloudTableSkeleton />
        ) : visibleTasks.length === 0 ? (
          <div className="p-12 text-center space-y-2">
            <div className="text-xs" style={{ color: 'var(--text-muted)' }}>
              {debouncedQuery
                ? `当前页未找到包含「${searchInput.trim()}」的云端任务`
                : '当前页没有任何 115 云端离线任务'}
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
            {/* Desktop Precision Table (>=1024px lg, resizable columns persisted to localStorage) */}
            <div className="hidden lg:block overflow-x-auto">
              <table
                className="w-full border-collapse text-xs table-fixed"
                style={{ minWidth: `${cloudMinTableWidth}px` }}
              >
                <colgroup>
                  {batchMode && <col style={{ width: `${BATCH_SELECT_COL_WIDTH}px` }} />}
                  {CLOUD_COLUMNS.map((col) => (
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
                      hasFlexOverride ? undefined : { width: `${CLOUD_ACTION_COL_WIDTH}px` }
                    }
                  />
                </colgroup>
                <thead>
                  <tr>
                    {batchMode && <th className="em-th text-center">选</th>}
                    {CLOUD_COLUMNS.map((col) => {
                      const alignRight = col.key === 'added'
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
                  {visibleTasks.map((t) => {
                    const st = getCloudStatusMeta(t)
                    const StatusIcon = st.icon
                    const isSelected = Boolean(batchMode && t.info_hash && selected.has(t.info_hash))
                    const pct =
                      typeof t.percent === 'number'
                        ? Math.max(0, Math.min(100, Math.round(t.percent)))
                        : t.status === 2
                        ? 100
                        : 0

                    return (
                      <tr
                        key={t.info_hash || t.name}
                        className={`em-row ${st.rowClass} ${isSelected ? 'em-row-selected' : ''}`}
                      >
                        {batchMode && (
                          <td className="em-td text-center">
                            {t.info_hash ? (
                              <button
                                type="button"
                                role="checkbox"
                                aria-checked={isSelected}
                                onClick={() => toggleSelect(t.info_hash!)}
                                className="relative p-1 rounded after:content-[''] after:absolute after:-inset-2.5"
                                aria-label={`选择 ${privacyMode ? maskResourceName(t.name) : t.name}`}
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
                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium"
                            style={{
                              backgroundColor: st.bg,
                              color: st.fg,
                              border: `1px solid ${st.border}`,
                            }}
                          >
                            <StatusIcon className="w-3 h-3 shrink-0" />
                            {t.status_label}
                          </span>
                        </td>
                        <td className="em-td overflow-hidden">
                          <div
                            className="font-medium truncate"
                            style={{ color: 'var(--text-primary)' }}
                            title={privacyMode ? maskResourceName(t.name) : t.name}
                          >
                            {privacyMode ? maskResourceName(t.name) : t.name}
                          </div>
                          {t.info_hash && (
                            <div className="font-mono text-xs truncate mt-0.5" style={{ color: 'var(--text-muted)' }}>
                              {privacyMode ? maskLink(t.info_hash) : `${t.info_hash.slice(0, 18)}…`}
                            </div>
                          )}
                        </td>
                        <td className="em-td whitespace-nowrap">
                          <div className="flex items-center gap-2">
                            <div className="flex-1 h-1.5 rounded-full overflow-hidden" style={{ backgroundColor: 'var(--bg-subtle)' }}>
                              <div
                                className="h-full rounded-full"
                                style={{ width: `${pct}%`, backgroundColor: st.bar }}
                              />
                            </div>
                            <span className="font-mono text-xs tabular-nums w-9 text-right" style={{ color: 'var(--text-secondary)' }}>
                              {pct}%
                            </span>
                          </div>
                        </td>
                        <td className="em-td text-right font-mono text-xs tabular-nums whitespace-nowrap" style={{ color: 'var(--text-muted)' }}>
                          {t.add_time_text || '—'}
                        </td>
                        <td className="em-td text-right whitespace-nowrap">
                          {t.info_hash && (
                            <div className="inline-flex items-center justify-end gap-1.5">
                              <button
                                type="button"
                                disabled={busyHash === t.info_hash || batchBusy}
                                onClick={() => requestDeleteSingle(t.info_hash!, t.name, false)}
                                className="em-btn-secondary h-7 px-2.5 rounded-md text-xs disabled:opacity-45"
                              >
                                仅删记录
                              </button>
                              <button
                                type="button"
                                disabled={busyHash === t.info_hash || batchBusy}
                                onClick={() => requestDeleteSingle(t.info_hash!, t.name, true)}
                                className="em-btn-danger h-7 px-2.5 rounded-md text-xs inline-flex items-center gap-1 disabled:opacity-45"
                              >
                                <Trash2 className="w-3 h-3 shrink-0" />
                                含源文件
                              </button>
                            </div>
                          )}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>

            {/* Compact & Mobile High-Density Opaque Rows (<1024px lg, >=44px touch targets) */}
            <div className="lg:hidden divide-y" style={{ borderColor: 'var(--border-subtle)' }}>
              {visibleTasks.map((t) => {
                const st = getCloudStatusMeta(t)
                const StatusIcon = st.icon
                const isSelected = Boolean(batchMode && t.info_hash && selected.has(t.info_hash))
                return (
                  <div
                    key={`m-${t.info_hash || t.name}`}
                    className={`em-row ${st.rowClass} ${isSelected ? 'em-row-selected' : ''} p-3.5 space-y-2.5`}
                    style={{ borderColor: 'var(--border-subtle)' }}
                  >
                    <div className="flex items-start gap-2.5">
                      {batchMode && t.info_hash && (
                        <button
                          type="button"
                          role="checkbox"
                          aria-checked={isSelected}
                          onClick={() => toggleSelect(t.info_hash!)}
                          className="relative p-1 mt-0.5 shrink-0 after:content-[''] after:absolute after:-inset-2.5"
                          aria-label={`选择 ${privacyMode ? maskResourceName(t.name) : t.name}`}
                        >
                          {isSelected ? (
                            <CheckSquare className="w-4 h-4" style={{ color: 'var(--accent)' }} />
                          ) : (
                            <Square className="w-4 h-4" style={{ color: 'var(--text-muted)' }} />
                          )}
                        </button>
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="flex items-start gap-1.5">
                          <StatusIcon className="w-4 h-4 shrink-0 mt-0.5" style={{ color: st.fg }} />
                          <span className="text-xs font-medium break-all" style={{ color: 'var(--text-primary)' }}>
                            {privacyMode ? maskResourceName(t.name) : t.name}
                          </span>
                        </div>
                        <div className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-xs pl-5.5 tabular-nums" style={{ color: 'var(--text-secondary)' }}>
                          <span className="font-medium">{t.status_label}</span>
                          {t.info_hash && (
                            <span className="font-mono" style={{ color: 'var(--text-muted)' }}>
                              {privacyMode ? maskLink(t.info_hash) : `${t.info_hash.slice(0, 14)}…`}
                            </span>
                          )}
                          {t.add_time_text && (
                            <span className="font-mono" style={{ color: 'var(--text-muted)' }}>{t.add_time_text}</span>
                          )}
                        </div>
                      </div>
                    </div>

                    {t.info_hash && (
                      <div className="flex items-center justify-end gap-2">
                        <button
                          type="button"
                          disabled={busyHash === t.info_hash || batchBusy}
                          onClick={() => requestDeleteSingle(t.info_hash!, t.name, false)}
                          className="em-btn-secondary min-h-[40px] px-3 rounded-lg text-xs disabled:opacity-45"
                        >
                          仅删记录
                        </button>
                        <button
                          type="button"
                          disabled={busyHash === t.info_hash || batchBusy}
                          onClick={() => requestDeleteSingle(t.info_hash!, t.name, true)}
                          className="em-btn-danger min-h-[40px] px-3 rounded-lg text-xs inline-flex items-center gap-1 disabled:opacity-45"
                        >
                          <Trash2 className="w-3.5 h-3.5 shrink-0" />
                          含源文件
                        </button>
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          </>
        )}
      </section>
      )}

      {/* Bottom Pagination */}
      {data && ((data.page_count || 1) > 1 || selectedCount > 0) && (
        <PaginationBar
          position="bottom"
          page={page}
          totalPages={data.page_count || 1}
          totalCount={data.total_count}
          loading={loading}
          onPageChange={(p) => void load(p, false)}
          leftSlot={selectedCount > 0 ? batchControlsSlot : undefined}
        />
      )}

      <DangerConfirmModal
        open={Boolean(confirmState)}
        title={confirmState?.title || ''}
        description={confirmState?.description || ''}
        targetLabel={(() => {
          if (confirmState?.rawTarget) {
            return privacyMode ? maskResourceName(confirmState.rawTarget) : confirmState.rawTarget
          }
          if (confirmState?.rawBatchTargets && confirmState.rawBatchTargets.length > 0) {
            const total = confirmState.rawBatchTargets.length
            const preview = confirmState.rawBatchTargets
              .slice(0, 5)
              .map((n) => (privacyMode ? maskResourceName(n) : n))
            return `${preview.join('、')}${total > 5 ? ` …等共 ${total} 条任务` : `（共 ${total} 条任务）`}`
          }
          return undefined
        })()}
        consequences={confirmState?.consequences}
        confirmLabel={confirmState?.confirmLabel || '确认'}
        confirmPhrase={confirmState?.confirmPhrase}
        tone={confirmState?.tone || 'danger'}
        loading={confirmBusy}
        onConfirm={runConfirm}
        onCancel={() => setConfirmState(null)}
      />
        </>
      )}
    </motion.div>
  )
}
