import React, { useEffect, useRef, useState } from 'react'
import {
  Key,
  Copy,
  RefreshCw,
  Shield,
  Terminal,
  Download,
  Upload,
  RotateCcw,
  Eye,
  EyeOff,
  ExternalLink,
  Info,
  Save,
  Plus,
  Trash2,
  Send,
  Folder,
  HardDrive,
  Loader2,
} from 'lucide-react'
import { api } from '../api/client'

interface Props {
  onToast: (msg: string, type?: 'success' | 'error' | 'info') => void
}

type SubTab = 'general' | 'core' | 'media' | 'backup'

export default function SettingsPage({ onToast }: Props) {
  const [subTab, setSubTab] = useState<SubTab>('general')
  const [settings, setSettings] = useState<any>(null)
  const [cfg, setCfg] = useState<any>(null)
  const [allowedUserText, setAllowedUserText] = useState('')
  const [savingCfg, setSavingCfg] = useState(false)
  const [restartingTg, setRestartingTg] = useState(false)
  const [guideHtml, setGuideHtml] = useState<string | null>(null)
  const [showKey, setShowKey] = useState(false)
  const [importing, setImporting] = useState(false)
  const importInputRef = useRef<HTMLInputElement | null>(null)

  // Password form
  const [curPwd, setCurPwd] = useState('')
  const [newPwd, setNewPwd] = useState('')
  const [newUser, setNewUser] = useState('')

  // Live logs
  const [logLines, setLogLines] = useState<string[]>([])
  const [autoScroll, setAutoScroll] = useState(true)
  const logBoxRef = useRef<HTMLDivElement | null>(null)

  const loadAll = async () => {
    try {
      const [sRes, cRes] = await Promise.all([api.getSettings(), api.getFullConfig()])
      setSettings(sRes)
      setCfg(cRes)
      setNewUser(sRes.username || 'admin')
      setAllowedUserText((cRes.allowed_user || []).join(', '))
    } catch (err: any) {
      onToast(err?.message || '读取配置失败', 'error')
    }
  }

  useEffect(() => {
    loadAll()

    const es = new EventSource('/api/v1/logs/stream?lines=150', { withCredentials: true })
    es.addEventListener('log_init', (ev: MessageEvent) => {
      try {
        const data = JSON.parse(ev.data)
        setLogLines(data.lines || [])
      } catch {}
    })
    es.addEventListener('log_append', (ev: MessageEvent) => {
      try {
        const data = JSON.parse(ev.data)
        if (Array.isArray(data.lines) && data.lines.length > 0) {
          setLogLines((prev) => [...prev, ...data.lines].slice(-500))
        }
      } catch {}
    })
    return () => es.close()
  }, [])

  useEffect(() => {
    if (autoScroll && logBoxRef.current) {
      logBoxRef.current.scrollTop = logBoxRef.current.scrollHeight
    }
  }, [logLines, autoScroll])

  const patchQuick = async (body: any, msg?: string) => {
    try {
      const res = await api.updateSettings(body)
      setSettings(res)
      if (res.auto_retry_guide_html) setGuideHtml(res.auto_retry_guide_html)
      else if (body.auto_retry_enabled === false) setGuideHtml(null)
      if (msg) onToast(msg, 'success')
    } catch (err: any) {
      onToast(err?.message || '更新设置失败', 'error')
    }
  }

  const saveConfigForm = async () => {
    if (!cfg) return
    setSavingCfg(true)
    try {
      const payload = {
        ...cfg,
        allowed_user: allowedUserText,
      }
      const saved = await api.saveFullConfig(payload)
      setCfg(saved)
      setAllowedUserText((saved.allowed_user || []).join(', '))
      const sRes = await api.getSettings()
      setSettings(sRes)
      onToast('配置已原子保存至 config.yaml 并热生效', 'success')
    } catch (err: any) {
      onToast(err?.message || '保存配置失败', 'error')
    } finally {
      setSavingCfg(false)
    }
  }

  const handleRestartTg = async () => {
    setRestartingTg(true)
    try {
      const st = await api.tgRestart()
      setCfg((prev: any) => (prev ? { ...prev, tg_status: st } : prev))
      onToast(`TG Bot 状态已同步：${st.state}`, 'success')
    } catch (err: any) {
      onToast(err?.message || '重启 TG Bot 失败', 'error')
    } finally {
      setRestartingTg(false)
    }
  }

  const handleImportConfig = async (file: File) => {
    if (!window.confirm('导入 config.yaml 将校验迁移并覆盖当前全部配置（旧配置会自动备份到 tmp/config.yaml.bak），确认继续？')) {
      return
    }
    setImporting(true)
    try {
      const res = await api.importConfigFile(file)
      onToast(res.message || '配置导入成功并已热生效', 'success')
      await loadAll()
    } catch (err: any) {
      onToast(err?.message || '导入配置失败', 'error')
    } finally {
      setImporting(false)
    }
  }

  const copyApiKey = async () => {
    if (!settings?.api_key) return
    try {
      await navigator.clipboard.writeText(settings.api_key)
      onToast('API Key 已复制到剪贴板', 'success')
    } catch {
      onToast('复制失败，请手动选中复制', 'error')
    }
  }

  const handleRotateKey = async () => {
    if (!window.confirm('重新生成 API Key 后，旧 Key 将立即失效。确认继续？')) return
    try {
      const res = await api.rotateApiKey()
      setSettings((s: any) => ({ ...s, api_key: res.api_key }))
      setShowKey(true)
      onToast('已生成新的 API Key 并写入 config.yaml', 'success')
    } catch (err: any) {
      onToast(err?.message || '重置 API Key 失败', 'error')
    }
  }

  const handleChangePwd = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!curPwd || newPwd.length < 6) {
      onToast('请输入当前密码，且新密码不少于 6 位', 'error')
      return
    }
    try {
      await api.changePassword(curPwd, newPwd, newUser)
      setCurPwd('')
      setNewPwd('')
      onToast('登录账号/密码已更新并同步至 config.yaml', 'success')
    } catch (err: any) {
      onToast(err?.message || '修改密码失败', 'error')
    }
  }

  // Category folder visual editor helpers
  const categories = cfg?.category_folder || []
  const setCategories = (next: any[]) => setCfg((prev: any) => ({ ...prev, category_folder: next }))

  const addCategory = () => {
    const idx = categories.length + 1
    setCategories([
      ...categories,
      { name: `cat_${idx}`, display_name: `新分类 ${idx}`, path_map: [{ name: '默认目录', path: '/115BotDownload' }] },
    ])
  }

  const updateCatField = (cIdx: number, field: string, value: string) => {
    const next = categories.map((c: any, i: number) => (i === cIdx ? { ...c, [field]: value } : c))
    setCategories(next)
  }

  const removeCategory = (cIdx: number) => {
    setCategories(categories.filter((_: any, i: number) => i !== cIdx))
  }

  const addSubPath = (cIdx: number) => {
    const next = categories.map((c: any, i: number) =>
      i === cIdx ? { ...c, path_map: [...(c.path_map || []), { name: '子目录', path: '/115BotDownload/Sub' }] } : c,
    )
    setCategories(next)
  }

  const updateSubPath = (cIdx: number, pIdx: number, field: 'name' | 'path', value: string) => {
    const next = categories.map((c: any, i: number) =>
      i === cIdx
        ? {
            ...c,
            path_map: (c.path_map || []).map((pm: any, j: number) => (j === pIdx ? { ...pm, [field]: value } : pm)),
          }
        : c,
    )
    setCategories(next)
  }

  const removeSubPath = (cIdx: number, pIdx: number) => {
    const next = categories.map((c: any, i: number) =>
      i === cIdx ? { ...c, path_map: (c.path_map || []).filter((_: any, j: number) => j !== pIdx) } : c,
    )
    setCategories(next)
  }

  const tgState = cfg?.tg_status?.state || 'unconfigured'
  const tgBadgeMap: Record<string, { text: string; cls: string }> = {
    running: { text: `在线 ${cfg?.tg_status?.bot_username || ''}`, cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' },
    starting: { text: '启动中', cls: 'bg-sky-50 text-sky-700 border-sky-200' },
    disabled: { text: '已关闭', cls: 'bg-slate-100 text-slate-600 border-slate-200' },
    unconfigured: { text: '未配置 Token', cls: 'bg-amber-50 text-amber-700 border-amber-200' },
    error: { text: '异常', cls: 'bg-rose-50 text-rose-700 border-rose-200' },
    stopped: { text: '已停止', cls: 'bg-slate-100 text-slate-600 border-slate-200' },
  }
  const tgBadge = tgBadgeMap[tgState] || tgBadgeMap.stopped
  const origin = typeof window !== 'undefined' ? window.location.origin : 'http://your-host:8115'

  return (
    <div className="space-y-4 sm:space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 className="text-lg sm:text-xl font-bold text-slate-900">全量配置与系统运维</h2>
          <p className="text-xs text-slate-500 mt-0.5">
            所有改动实时原子写入 <code className="text-slate-700">config/config.yaml</code>（Schema v{cfg?.config_version ?? 2} / DB v{cfg?.db_schema_version ?? 2}）
          </p>
        </div>
        {(subTab === 'core' || subTab === 'media') && (
          <button
            type="button"
            onClick={saveConfigForm}
            disabled={savingCfg}
            className="min-h-[38px] px-4 py-2 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white text-xs sm:text-sm font-medium inline-flex items-center gap-1.5 shadow-xs disabled:opacity-60"
          >
            {savingCfg ? <Loader2 className="w-4 h-4 animate-spin" /> : <Save className="w-4 h-4" />}
            保存全部配置
          </button>
        )}
      </div>

      {/* 分组子导航栏 */}
      <div className="flex items-center gap-2 overflow-x-auto pb-1">
        {[
          { id: 'general', label: '常用与重试' },
          { id: 'core', label: '115 / TG / 目录' },
          { id: 'media', label: '清理 / STRM / Aria2' },
          { id: 'backup', label: '导入导出 / 安全 / 日志' },
        ].map((t) => (
          <button
            key={t.id}
            type="button"
            onClick={() => setSubTab(t.id as SubTab)}
            className={`shrink-0 px-3.5 py-2 rounded-xl text-xs font-medium border transition ${
              subTab === t.id
                ? 'bg-indigo-600 text-white border-indigo-600 shadow-xs'
                : 'bg-white text-slate-600 border-slate-200 hover:bg-slate-50'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {/* Tab 1: 常用与自动重试 */}
      {subTab === 'general' && (
        <div className="space-y-4">
          <div className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-4">
            <div className="flex items-center justify-between gap-3">
              <div>
                <h3 className="text-sm font-semibold text-slate-900">自动重试机制</h3>
                <p className="text-xs text-slate-500 mt-0.5">默认关闭；开启后对未完成任务按 2 倍退避自动重新提交</p>
              </div>
              <button
                type="button"
                onClick={() =>
                  patchQuick(
                    { auto_retry_enabled: !settings?.auto_retry_enabled },
                    settings?.auto_retry_enabled ? '已关闭自动重试机制' : '已开启自动重试机制',
                  )
                }
                className={`relative w-12 h-7 rounded-full transition ${
                  settings?.auto_retry_enabled ? 'bg-indigo-600' : 'bg-slate-300'
                }`}
              >
                <span
                  className={`absolute top-1 left-1 w-5 h-5 rounded-full bg-white shadow transition-transform ${
                    settings?.auto_retry_enabled ? 'translate-x-5' : ''
                  }`}
                />
              </button>
            </div>

            {guideHtml && (
              <div className="rounded-xl bg-indigo-50/80 border border-indigo-200 p-3.5 text-xs text-indigo-950 space-y-1">
                <div className="flex items-center gap-1.5 font-semibold text-indigo-700 mb-1">
                  <Info className="w-4 h-4" /> 自动重试使用说明
                </div>
                <div className="leading-relaxed whitespace-pre-line" dangerouslySetInnerHTML={{ __html: guideHtml }} />
              </div>
            )}

            <div>
              <div className="text-xs text-slate-500 mb-2">最长等待上限（每次翻倍，达到上限后标记失败）</div>
              <div className="flex flex-wrap gap-2">
                {(settings?.retry_cap_options || []).map((opt: any) => {
                  const active = settings?.retry_max_wait_hours === opt.hours
                  return (
                    <button
                      key={opt.hours}
                      type="button"
                      onClick={() => patchQuick({ retry_max_wait_hours: opt.hours }, `重试上限已改为 ${opt.label}`)}
                      className={`px-3 py-1.5 rounded-xl text-xs font-medium border transition ${
                        active
                          ? 'bg-indigo-600 text-white border-indigo-600'
                          : 'bg-slate-50 text-slate-700 border-slate-200 hover:bg-slate-100'
                      }`}
                    >
                      {opt.label}
                    </button>
                  )
                })}
              </div>
              {settings?.retry_wait_chain && (
                <div className="mt-2.5 text-[11px] text-slate-500 bg-slate-50 rounded-xl px-3 py-2 font-mono break-all">
                  等待序列（共 {settings.retry_attempt_count} 次）：{settings.retry_wait_chain}
                </div>
              )}
            </div>
          </div>

          <div className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-4">
            <div className="flex items-center justify-between gap-3">
              <div>
                <h3 className="text-sm font-semibold text-slate-900">Web / API 下载完成同步通知 Telegram</h3>
                <p className="text-xs text-slate-500 mt-0.5">开启后，从 Web 或 REST API 提交的下载完成时会同步发一条汇总到 TG</p>
              </div>
              <button
                type="button"
                onClick={() =>
                  patchQuick(
                    { notify_tg_on_web_download: !settings?.notify_tg_on_web_download },
                    '已更新 Telegram 通知设置',
                  )
                }
                className={`relative w-12 h-7 rounded-full transition ${
                  settings?.notify_tg_on_web_download ? 'bg-indigo-600' : 'bg-slate-300'
                }`}
              >
                <span
                  className={`absolute top-1 left-1 w-5 h-5 rounded-full bg-white shadow transition-transform ${
                    settings?.notify_tg_on_web_download ? 'translate-x-5' : ''
                  }`}
                />
              </button>
            </div>

            <div className="pt-2 border-t border-slate-100 flex flex-wrap items-center justify-between gap-2 text-xs">
              <div className="text-slate-600 truncate">
                当前默认目录：<code className="text-indigo-700 font-medium">{settings?.default_save_path || '未设置'}</code>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={async () => {
                    await api.resetDefaultPath()
                    loadAll()
                    onToast('已重置记住的默认目录', 'success')
                  }}
                  className="px-3 py-1.5 rounded-xl border border-slate-200 hover:bg-slate-50 text-slate-700 inline-flex items-center gap-1"
                >
                  <RotateCcw className="w-3.5 h-3.5" /> 重置默认目录
                </button>
                <button
                  type="button"
                  onClick={async () => {
                    await api.reloadConfig()
                    loadAll()
                    onToast('已从磁盘重载 config.yaml', 'success')
                  }}
                  className="px-3 py-1.5 rounded-xl bg-slate-900 text-white hover:bg-slate-800 inline-flex items-center gap-1"
                >
                  <RefreshCw className="w-3.5 h-3.5" /> 重载磁盘配置
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Tab 2: 115 / TG / 分类目录 */}
      {subTab === 'core' && cfg && (
        <div className="space-y-4">
          {/* Telegram Bot 热启停卡片 */}
          <div className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Send className="w-4 h-4 text-indigo-600" />
                <h3 className="text-sm font-semibold text-slate-900">Telegram 机器人（支持热启停）</h3>
                <span className={`text-[11px] font-medium px-2 py-0.5 rounded-full border ${tgBadge.cls}`}>
                  {tgBadge.text}
                </span>
              </div>
              <div className="flex items-center gap-2">
                <label className="text-xs text-slate-700 inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={Boolean(cfg.tg_enabled)}
                    onChange={(e) => setCfg({ ...cfg, tg_enabled: e.target.checked })}
                    className="accent-indigo-600"
                  />
                  启用 TG Bot
                </label>
                <button
                  type="button"
                  onClick={handleRestartTg}
                  disabled={restartingTg}
                  className="px-2.5 py-1.5 rounded-lg border border-slate-200 text-slate-700 hover:bg-slate-50 text-xs inline-flex items-center gap-1"
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${restartingTg ? 'animate-spin' : ''}`} /> 热重启
                </button>
              </div>
            </div>

            {cfg.tg_status?.last_error && (
              <div className="text-xs text-rose-600 bg-rose-50 border border-rose-200 rounded-xl px-3 py-2">
                最近异常：{cfg.tg_status.last_error}
              </div>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="block text-xs text-slate-500 mb-1">Bot Token</label>
                <input
                  type="text"
                  value={cfg.bot_token || ''}
                  onChange={(e) => setCfg({ ...cfg, bot_token: e.target.value })}
                  placeholder="123456:ABC-DEF..."
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-xs sm:text-sm font-mono"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">允许的 TG 用户 ID（多个用逗号分隔）</label>
                <input
                  type="text"
                  value={allowedUserText}
                  onChange={(e) => setAllowedUserText(e.target.value)}
                  placeholder="123456789, 987654321"
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-xs sm:text-sm"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">115 开放平台 AppID</label>
                <input
                  type="text"
                  value={cfg.app_id_115 || ''}
                  onChange={(e) => setCfg({ ...cfg, app_id_115: e.target.value })}
                  placeholder="100195123"
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-xs sm:text-sm"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">默认下载目录</label>
                <input
                  type="text"
                  value={cfg.default_save_path || ''}
                  onChange={(e) => setCfg({ ...cfg, default_save_path: e.target.value })}
                  placeholder="/影视/电影/外语电影"
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-xs sm:text-sm"
                />
              </div>
            </div>

            <div className="pt-2 border-t border-slate-100 grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div>
                <label className="block text-xs text-slate-500 mb-1">大视频转存 Bot 名称（可选）</label>
                <input
                  type="text"
                  value={cfg.bot_name || ''}
                  onChange={(e) => setCfg({ ...cfg, bot_name: e.target.value })}
                  placeholder="@my_115_bot"
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">TG API ID（可选）</label>
                <input
                  type="text"
                  value={cfg.tg_api_id || ''}
                  onChange={(e) => setCfg({ ...cfg, tg_api_id: e.target.value })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">TG API Hash（可选）</label>
                <input
                  type="text"
                  value={cfg.tg_api_hash || ''}
                  onChange={(e) => setCfg({ ...cfg, tg_api_hash: e.target.value })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs"
                />
              </div>
            </div>
          </div>

          {/* 分类目录可视化编辑器 */}
          <div className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-slate-900 flex items-center gap-1.5">
                <Folder className="w-4 h-4 text-indigo-600" />
                分类下载目录配置
              </h3>
              <button
                type="button"
                onClick={addCategory}
                className="px-3 py-1.5 rounded-xl bg-indigo-50 text-indigo-700 hover:bg-indigo-100 text-xs font-medium inline-flex items-center gap-1"
              >
                <Plus className="w-3.5 h-3.5" /> 新增分类
              </button>
            </div>

            {categories.length === 0 ? (
              <div className="text-xs text-slate-400 py-4 text-center">暂无分类目录，点击右上角「新增分类」添加</div>
            ) : (
              <div className="space-y-3">
                {categories.map((cat: any, cIdx: number) => (
                  <div key={cIdx} className="rounded-xl border border-slate-200 bg-slate-50/70 p-3 space-y-2.5">
                    <div className="flex flex-wrap items-center gap-2">
                      <input
                        type="text"
                        value={cat.display_name || ''}
                        onChange={(e) => updateCatField(cIdx, 'display_name', e.target.value)}
                        placeholder="分类显示名（如：电影）"
                        className="flex-1 min-w-[120px] px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white text-xs font-medium"
                      />
                      <input
                        type="text"
                        value={cat.name || ''}
                        onChange={(e) => updateCatField(cIdx, 'name', e.target.value)}
                        placeholder="标识（如：movies）"
                        className="w-28 px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white text-xs font-mono"
                      />
                      <button
                        type="button"
                        onClick={() => addSubPath(cIdx)}
                        className="px-2.5 py-1.5 rounded-lg bg-white border border-slate-200 text-indigo-600 text-xs hover:bg-indigo-50"
                      >
                        + 子目录
                      </button>
                      <button
                        type="button"
                        onClick={() => removeCategory(cIdx)}
                        className="p-1.5 rounded-lg text-rose-500 hover:bg-rose-50"
                        title="删除分类"
                      >
                        <Trash2 className="w-4 h-4" />
                      </button>
                    </div>
                    <div className="space-y-1.5 pl-2">
                      {(cat.path_map || []).map((pm: any, pIdx: number) => (
                        <div key={pIdx} className="flex items-center gap-2">
                          <input
                            type="text"
                            value={pm.name || ''}
                            onChange={(e) => updateSubPath(cIdx, pIdx, 'name', e.target.value)}
                            placeholder="子目录名称"
                            className="w-28 sm:w-36 px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white text-xs"
                          />
                          <input
                            type="text"
                            value={pm.path || ''}
                            onChange={(e) => updateSubPath(cIdx, pIdx, 'path', e.target.value)}
                            placeholder="/115/路径"
                            className="flex-1 px-2.5 py-1.5 rounded-lg border border-slate-200 bg-white text-xs font-mono"
                          />
                          <button
                            type="button"
                            onClick={() => removeSubPath(cIdx, pIdx)}
                            className="p-1 rounded-lg text-slate-400 hover:text-rose-600"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Tab 3: 清理 / 交互 / STRM / Emby / Aria2 */}
      {subTab === 'media' && cfg && (
        <div className="space-y-4">
          <div className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-3">
            <h3 className="text-sm font-semibold text-slate-900">垃圾清理与交互防抖参数</h3>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div>
                <label className="block text-xs text-slate-500 mb-1">自动清理垃圾文件</label>
                <select
                  value={cfg.clean_policy?.switch || 'on'}
                  onChange={(e) => setCfg({ ...cfg, clean_policy: { ...(cfg.clean_policy || {}), switch: e.target.value } })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm"
                >
                  <option value="on">开启 (on)</option>
                  <option value="off">关闭 (off)</option>
                </select>
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">小于此体积自动删除</label>
                <input
                  type="text"
                  value={cfg.clean_policy?.less_than || '400M'}
                  onChange={(e) => setCfg({ ...cfg, clean_policy: { ...(cfg.clean_policy || {}), less_than: e.target.value } })}
                  placeholder="400M"
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">日志级别</label>
                <select
                  value={cfg.log_level || 'info'}
                  onChange={(e) => setCfg({ ...cfg, log_level: e.target.value })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm"
                >
                  <option value="debug">debug</option>
                  <option value="info">info</option>
                  <option value="warning">warning</option>
                  <option value="error">error</option>
                </select>
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">消息合并间隔（毫秒）</label>
                <input
                  type="number"
                  value={cfg.msgs_merge_interval ?? 3000}
                  onChange={(e) => setCfg({ ...cfg, msgs_merge_interval: Number(e.target.value) })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">TG 面板防抖间隔（秒）</label>
                <input
                  type="number"
                  step="0.5"
                  value={cfg.panel_refresh_debounce_sec ?? 3}
                  onChange={(e) => setCfg({ ...cfg, panel_refresh_debounce_sec: Number(e.target.value) })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">文件确认超时自动下载（秒，0 禁用）</label>
                <input
                  type="number"
                  value={cfg.file_confirm_auto_timeout_sec ?? 30}
                  onChange={(e) => setCfg({ ...cfg, file_confirm_auto_timeout_sec: Number(e.target.value) })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm"
                />
              </div>
            </div>
          </div>

          <div className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-slate-900">STRM 软链与 Emby 通知</h3>
              <label className="text-xs text-slate-700 inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={Boolean(cfg.create_strm)}
                  onChange={(e) => setCfg({ ...cfg, create_strm: e.target.checked })}
                  className="accent-indigo-600"
                />
                下载完成后生成 .strm
              </label>
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="block text-xs text-slate-500 mb-1">CD2 挂载根目录 (mount_root)</label>
                <input
                  type="text"
                  value={cfg.mount_root || ''}
                  onChange={(e) => setCfg({ ...cfg, mount_root: e.target.value })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">STRM 输出根目录 (strm_root)</label>
                <input
                  type="text"
                  value={cfg.strm_root || ''}
                  onChange={(e) => setCfg({ ...cfg, strm_root: e.target.value })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">Emby 服务器地址</label>
                <input
                  type="text"
                  value={cfg.emby_server || ''}
                  onChange={(e) => setCfg({ ...cfg, emby_server: e.target.value })}
                  placeholder="http://emby:8096"
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">Emby API Key</label>
                <input
                  type="text"
                  value={cfg.emby_api_key || ''}
                  onChange={(e) => setCfg({ ...cfg, emby_api_key: e.target.value })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs sm:text-sm font-mono"
                />
              </div>
            </div>
          </div>

          <div className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-slate-900">Aria2 推送配置</h3>
              <label className="text-xs text-slate-700 inline-flex items-center gap-1.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={Boolean(cfg.aria2?.enable)}
                  onChange={(e) => setCfg({ ...cfg, aria2: { ...(cfg.aria2 || {}), enable: e.target.checked } })}
                  className="accent-indigo-600"
                />
                启用 Aria2
              </label>
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div>
                <label className="block text-xs text-slate-500 mb-1">设备名称</label>
                <input
                  type="text"
                  value={cfg.aria2?.device_name || ''}
                  onChange={(e) => setCfg({ ...cfg, aria2: { ...(cfg.aria2 || {}), device_name: e.target.value } })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">RPC 地址</label>
                <input
                  type="text"
                  value={cfg.aria2?.host || ''}
                  onChange={(e) => setCfg({ ...cfg, aria2: { ...(cfg.aria2 || {}), host: e.target.value } })}
                  placeholder="http://127.0.0.1"
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">RPC 端口</label>
                <input
                  type="number"
                  value={cfg.aria2?.port ?? 6800}
                  onChange={(e) => setCfg({ ...cfg, aria2: { ...(cfg.aria2 || {}), port: Number(e.target.value) } })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs"
                />
              </div>
              <div>
                <label className="block text-xs text-slate-500 mb-1">RPC 密钥</label>
                <input
                  type="text"
                  value={cfg.aria2?.rpc_secret || ''}
                  onChange={(e) => setCfg({ ...cfg, aria2: { ...(cfg.aria2 || {}), rpc_secret: e.target.value } })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs font-mono"
                />
              </div>
              <div className="sm:col-span-2">
                <label className="block text-xs text-slate-500 mb-1">Aria2 下载目录</label>
                <input
                  type="text"
                  value={cfg.aria2?.dowload_path || '/Downloads'}
                  onChange={(e) => setCfg({ ...cfg, aria2: { ...(cfg.aria2 || {}), dowload_path: e.target.value } })}
                  className="w-full px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 text-xs"
                />
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Tab 4: 配置导入导出 / API Key / 改密 / 实时日志 */}
      {subTab === 'backup' && (
        <div className="space-y-4">
          {/* config.yaml 备份导出与导入 */}
          <div className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-3">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-sm font-semibold text-slate-900 flex items-center gap-1.5">
                <HardDrive className="w-4 h-4 text-indigo-500" />
                config.yaml 备份导出与导入迁移
              </h3>
              <span className="text-[11px] font-mono bg-indigo-50 text-indigo-700 px-2 py-0.5 rounded-full">
                config v{cfg?.config_version ?? 2} · db v{cfg?.db_schema_version ?? 2}
              </span>
            </div>
            <p className="text-xs text-slate-500 leading-relaxed">
              所有持久用户数据固定存放在 <code className="text-slate-700">{cfg?.data_dir || 'config/'}</code>（运行日志独立存放在{' '}
              <code className="text-slate-700">{cfg?.log_file || 'tmp/115bot.log'}</code>），外部脚本可随时热备份该目录。
              也可直接导出/导入单文件 <code>config.yaml</code>（含完整凭据与 Schema 版本号，便于跨版本与换机迁移）。
            </p>
            <div className="flex flex-wrap items-center gap-2.5 pt-1">
              <a
                href="/api/v1/config/export"
                className="px-4 py-2 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white text-xs font-medium inline-flex items-center gap-1.5"
              >
                <Download className="w-3.5 h-3.5" /> 导出 config.yaml
              </a>
              <input
                ref={importInputRef}
                type="file"
                accept=".yaml,.yml"
                className="hidden"
                onChange={(e) => {
                  const f = e.target.files?.[0]
                  if (f) handleImportConfig(f)
                  e.target.value = ''
                }}
              />
              <button
                type="button"
                disabled={importing}
                onClick={() => importInputRef.current?.click()}
                className="px-4 py-2 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 text-xs font-medium inline-flex items-center gap-1.5"
              >
                {importing ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Upload className="w-3.5 h-3.5" />}
                导入 config.yaml 并热生效
              </button>
            </div>
          </div>

          {/* API Key 与外部调用示例 */}
          <div className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-slate-900 flex items-center gap-1.5">
                <Key className="w-4 h-4 text-indigo-500" />
                REST API 密钥与调用
              </h3>
              <a
                href="/docs"
                target="_blank"
                rel="noreferrer"
                className="text-xs font-medium text-indigo-600 hover:text-indigo-700 inline-flex items-center gap-1"
              >
                打开 Swagger /docs <ExternalLink className="w-3.5 h-3.5" />
              </a>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <div className="flex-1 min-w-[200px] px-3 py-2 rounded-xl bg-slate-50 border border-slate-200 font-mono text-xs text-slate-800 truncate">
                {showKey ? settings?.api_key : '••••••••••••••••••••••••••••••••'}
              </div>
              <button
                type="button"
                onClick={() => setShowKey((v) => !v)}
                className="p-2 rounded-xl border border-slate-200 hover:bg-slate-50 text-slate-600"
                title={showKey ? '隐藏' : '显示'}
              >
                {showKey ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
              </button>
              <button
                type="button"
                onClick={copyApiKey}
                className="px-3 py-2 rounded-xl bg-indigo-50 text-indigo-700 hover:bg-indigo-100 text-xs font-medium inline-flex items-center gap-1"
              >
                <Copy className="w-3.5 h-3.5" /> 复制
              </button>
              <button
                type="button"
                onClick={handleRotateKey}
                className="px-3 py-2 rounded-xl border border-rose-200 text-rose-600 hover:bg-rose-50 text-xs font-medium"
              >
                重新生成
              </button>
            </div>

            <pre className="text-[11px] bg-slate-900 text-slate-200 rounded-xl p-3 overflow-x-auto leading-relaxed">
{`curl -X POST "${origin}/api/v1/downloads/submit" \\
  -H "X-API-Key: ${showKey ? settings?.api_key || 'YOUR_API_KEY' : '<YOUR_API_KEY>'}" \\
  -H "Content-Type: application/json" \\
  -d '{"links":["magnet:?xt=urn:btih:..."],"notify_tg":true}'`}
            </pre>
          </div>

          {/* 修改 Web 登录密码 */}
          <form onSubmit={handleChangePwd} className="bg-white rounded-2xl border border-slate-200/80 p-4 sm:p-5 shadow-xs space-y-3">
            <h3 className="text-sm font-semibold text-slate-900 flex items-center gap-1.5">
              <Shield className="w-4 h-4 text-indigo-500" />
              修改 Web 登录账号 / 密码
            </h3>
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <input
                type="text"
                value={newUser}
                onChange={(e) => setNewUser(e.target.value)}
                placeholder="用户名"
                className="px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-xs sm:text-sm"
              />
              <input
                type="password"
                value={curPwd}
                onChange={(e) => setCurPwd(e.target.value)}
                placeholder="当前密码"
                className="px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-xs sm:text-sm"
              />
              <input
                type="password"
                value={newPwd}
                onChange={(e) => setNewPwd(e.target.value)}
                placeholder="新密码（至少 6 位）"
                className="px-3 py-2 rounded-xl border border-slate-200 bg-slate-50 focus:bg-white text-xs sm:text-sm"
              />
            </div>
            <button
              type="submit"
              className="px-4 py-2 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white text-xs font-medium"
            >
              保存新密码
            </button>
          </form>

          {/* 实时日志终端 */}
          <div className="bg-slate-900 rounded-2xl border border-slate-800 p-4 shadow-xs space-y-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs font-semibold text-slate-200 flex items-center gap-1.5">
                <Terminal className="w-4 h-4 text-emerald-400" />
                实时运行日志（tmp/115bot.log）
              </div>
              <div className="flex items-center gap-2">
                <label className="text-[11px] text-slate-400 inline-flex items-center gap-1.5 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={autoScroll}
                    onChange={(e) => setAutoScroll(e.target.checked)}
                    className="accent-emerald-500"
                  />
                  自动滚动
                </label>
                <a
                  href="/api/v1/logs/download"
                  className="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 text-[11px] inline-flex items-center gap-1"
                >
                  <Download className="w-3 h-3" /> 下载完整日志
                </a>
              </div>
            </div>
            <div
              ref={logBoxRef}
              className="h-64 overflow-y-auto font-mono text-[11px] leading-relaxed text-slate-300 bg-slate-950/70 rounded-xl p-3 space-y-0.5"
            >
              {logLines.length === 0 ? (
                <div className="text-slate-500">暂无日志输出...</div>
              ) : (
                logLines.map((line, idx) => (
                  <div
                    key={idx}
                    className={`break-all ${
                      line.includes('ERROR')
                        ? 'text-rose-400'
                        : line.includes('WARN')
                        ? 'text-amber-300'
                        : 'text-slate-300'
                    }`}
                  >
                    {line}
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
