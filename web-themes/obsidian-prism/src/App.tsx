import React, { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  LayoutDashboard,
  DownloadCloud,
  ListTodo,
  Cloud,
  Palette,
  Settings,
  LogOut,
  Loader2,
  ExternalLink,
  Search,
  ChevronRight,
  ChevronDown,
  PanelLeftClose,
  PanelLeftOpen,
  Sliders,
  KeyRound,
  Sparkles,
  FileCode2,
  Sun,
  Moon,
  Monitor,
  QrCode,
  LifeBuoy,
  Cpu,
  EyeOff,
  ShieldCheck,
  AlertTriangle,
  RefreshCw,
  FolderArchive,
} from 'lucide-react'
import { MotionConfig } from 'motion/react'
import { Toaster, toast } from 'sonner'
import {
  ApiError,
  api,
  clearAccountScopedCaches,
  clearAllClientCache,
  markAuthSessionActive,
  setUnauthorizedHandler,
  type ThemeMode,
} from '@shared/api/client'
import { useColorMode } from '@shared/hooks/useColorMode'
import {
  getPrivacySafeErrorMessage,
  maskAccount,
  readStoredPrivacyMode,
  usePrivacyMode,
} from '@shared/hooks/usePrivacyMode'
import {
  scrollToSettingAnchor,
  useUrlRouter,
  type RouteTab,
  type SettingsSection,
  type TaskFilter,
} from '@shared/hooks/useUrlRouter'
import { CommandPalette, type CommandItem } from '@shared/components/CommandPalette'
import { DangerConfirmModal } from '@shared/components/DangerConfirmModal'
import { PrivacyModeToggle } from '@shared/components/PrivacyModeToggle'
import { PrismBrandMark } from './components/PrismBrandMark'
import { ColorModeToggle } from './components/ColorModeToggle'
import LoginPage from './pages/LoginPage'
import SetupWizardPage from './pages/SetupWizardPage'
import type { ObsidianThemeOptions } from './pages/ThemesPage'
import type { CloudSubView } from './pages/CloudPage'

// Lazy-load authenticated cockpit views so unauthenticated visitors pay zero dashboard JS cost
const DashboardPage = lazy(() => import('./pages/DashboardPage'))
const DownloadPage = lazy(() => import('./pages/DownloadPage'))
const TasksPage = lazy(() => import('./pages/TasksPage'))
const CloudPage = lazy(() => import('./pages/CloudPage'))
const ThemesPage = lazy(() => import('./pages/ThemesPage'))
const SettingsPage = lazy(() => import('./pages/SettingsPage'))

const PRIMARY_NAV: Array<{
  id: Exclude<RouteTab, 'settings'>
  label: string
  shortLabel: string
  icon: React.ComponentType<{ className?: string; style?: React.CSSProperties }>
}> = [
  { id: 'dashboard', label: '总览', shortLabel: '总览', icon: LayoutDashboard },
  { id: 'download', label: '添加下载', shortLabel: '下载', icon: DownloadCloud },
  { id: 'tasks', label: '任务队列', shortLabel: '队列', icon: ListTodo },
  { id: 'cloud', label: '115 云端', shortLabel: '云端', icon: Cloud },
  { id: 'themes', label: '皮肤中心', shortLabel: '皮肤', icon: Palette },
]

const SETTINGS_CHILDREN: Array<{
  id: SettingsSection
  label: string
  icon: React.ComponentType<{ className?: string; style?: React.CSSProperties }>
}> = [
  { id: 'general', label: '常规运行', icon: Sliders },
  { id: 'core', label: '核心凭证', icon: KeyRound },
  { id: 'media', label: '媒体与清理', icon: Sparkles },
  { id: 'backup', label: '配置与实时日志', icon: FileCode2 },
]

const DEFAULT_OPTIONS: ObsidianThemeOptions = {
  density: 'comfortable',
  reduce_motion: false,
  sidebar_collapsed: false,
}

function readLocalOptions(): ObsidianThemeOptions {
  try {
    const raw = window.localStorage.getItem('obsidian_prism_options')
    if (raw) {
      const parsed = JSON.parse(raw)
      return {
        density: parsed.density === 'compact' ? 'compact' : 'comfortable',
        reduce_motion: Boolean(parsed.reduce_motion),
        sidebar_collapsed: Boolean(parsed.sidebar_collapsed),
      }
    }
  } catch {}
  return DEFAULT_OPTIONS
}

function PageSkeletonFallback() {
  return (
    <div className="space-y-6" aria-busy="true" aria-label="正在加载页面模块">
      <div className="flex items-center justify-between gap-4">
        <div className="space-y-2">
          <div className="prism-skeleton h-7 w-40 rounded-lg" />
          <div className="prism-skeleton h-4 w-72 max-w-[70vw] rounded-md" />
        </div>
        <div className="flex items-center gap-2">
          <div className="prism-skeleton h-9 w-24 rounded-xl" />
          <div className="prism-skeleton h-9 w-24 rounded-xl" />
        </div>
      </div>
      <div className="prism-skeleton h-12 w-full rounded-2xl" />
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-5">
        <div className="prism-card rounded-2xl lg:col-span-2 h-52 space-y-4">
          <div className="prism-skeleton h-5 w-48" />
          <div className="prism-skeleton h-8 w-36" />
          <div className="prism-skeleton h-3 w-full rounded-full" />
        </div>
        <div className="prism-card rounded-2xl h-52 space-y-4">
          <div className="prism-skeleton h-5 w-32" />
          <div className="prism-skeleton h-8 w-28" />
          <div className="prism-skeleton h-3 w-full rounded-full" />
        </div>
      </div>
    </div>
  )
}

interface PendingNav {
  tab: RouteTab
  section?: SettingsSection
  replace?: boolean
  taskFilter?: TaskFilter
  after?: () => void
}

export default function App() {
  const { mode, resolved, setMode } = useColorMode('dark', {
    darkThemeColor: '#09090B',
    lightThemeColor: '#EDF1F5',
  })
  const { privacyMode, togglePrivacyMode } = usePrivacyMode()
  const { tab, section, taskFilter, navigate } = useUrlRouter()

  const [checkingAuth, setCheckingAuth] = useState(true)
  const [bootError, setBootError] = useState<string | null>(null)
  const [retryingBoot, setRetryingBoot] = useState(false)
  const [initialized, setInitialized] = useState(true)
  const [username, setUsername] = useState<string | null>(null)
  const [loggingOut, setLoggingOut] = useState(false)
  const [themeBadgeLabel, setThemeBadgeLabel] = useState('Obsidian Prism')
  const [themeOptions, setThemeOptions] = useState<ObsidianThemeOptions>(() => readLocalOptions())
  const [settingsTreeOpen, setSettingsTreeOpen] = useState(true)
  const [collapsedFlyoutOpen, setCollapsedFlyoutOpen] = useState(false)
  const [cmdOpen, setCmdOpen] = useState(false)
  const [autoOpenQr, setAutoOpenQr] = useState(false)
  const [settingsDiscardNonce, setSettingsDiscardNonce] = useState(0)
  const [runtimePreview, setRuntimePreview] = useState(false)
  const [docsEnabled, setDocsEnabled] = useState(false)
  const [cloudView, setCloudView] = useState<CloudSubView>(() => {
    if (typeof window === 'undefined') return 'tasks'
    const params = new URLSearchParams(window.location.search)
    return params.get('tab') === 'cloud' && params.get('view') === 'files' ? 'files' : 'tasks'
  })
  const [isMobileViewport, setIsMobileViewport] = useState<boolean>(() =>
    typeof window !== 'undefined' && window.matchMedia
      ? window.matchMedia('(max-width: 1023px)').matches
      : false,
  )

  // Unsaved settings navigation guard (synced to React state for reactive Toaster offset)
  const settingsDirtyRef = useRef(false)
  const [settingsDirty, setSettingsDirty] = useState(false)
  const [settingsSaveBarHeight, setSettingsSaveBarHeight] = useState(0)
  const [topNavClearance, setTopNavClearance] = useState(68)
  const desktopHeaderRef = useRef<HTMLElement | null>(null)
  const mobileHeaderRef = useRef<HTMLElement | null>(null)
  const [pendingNav, setPendingNav] = useState<PendingNav | null>(null)

  // Debounced theme options persistence
  const optionsPatchTimerRef = useRef<number | null>(null)
  const pendingOptionsRef = useRef<ObsidianThemeOptions | null>(null)
  const flyoutTriggerRef = useRef<HTMLButtonElement | null>(null)

  const isPreviewMode =
    runtimePreview ||
    (typeof window !== 'undefined' &&
      Boolean(new URLSearchParams(window.location.search).get('theme_preview')))

  // Responsive viewport listener for Toaster placement (aligns <= 1023px tablet/mobile to top-center to avoid bottom nav & sticky bar)
  useEffect(() => {
    if (typeof window === 'undefined' || !window.matchMedia) return
    const mq = window.matchMedia('(max-width: 1023px)')
    const sync = () => setIsMobileViewport(mq.matches)
    sync()
    if (typeof mq.addEventListener === 'function') {
      mq.addEventListener('change', sync)
      return () => mq.removeEventListener('change', sync)
    }
    mq.addListener(sync)
    return () => mq.removeListener(sync)
  }, [])

  // P2-05: Measure actual sticky top header height so top-center/top-right Toasts clear header on 390px, 601-1023px & desktop short pages
  useEffect(() => {
    if (typeof window === 'undefined') return
    const measure = () => {
      const nodes = [desktopHeaderRef.current, mobileHeaderRef.current]
      let maxBottom = 0
      for (const el of nodes) {
        if (!el) continue
        const r = el.getBoundingClientRect()
        if (r.height > 0 && r.bottom > 0 && r.top >= -1 && r.bottom <= 200) {
          maxBottom = Math.max(maxBottom, Math.ceil(r.bottom))
        }
      }
      setTopNavClearance(maxBottom > 0 ? maxBottom + 12 : 68)
    }
    measure()
    window.addEventListener('resize', measure)
    window.addEventListener('scroll', measure, { passive: true })
    let ro: ResizeObserver | null = null
    if (typeof ResizeObserver !== 'undefined') {
      ro = new ResizeObserver(measure)
      if (desktopHeaderRef.current) ro.observe(desktopHeaderRef.current)
      if (mobileHeaderRef.current) ro.observe(mobileHeaderRef.current)
    }
    return () => {
      window.removeEventListener('resize', measure)
      window.removeEventListener('scroll', measure)
      ro?.disconnect()
    }
  }, [tab, isMobileViewport, username, initialized])

  // Apply density & reduced-motion data attributes immediately to <html>
  useEffect(() => {
    document.documentElement.dataset.density = themeOptions.density
    document.documentElement.dataset.reduceMotion = themeOptions.reduce_motion ? 'true' : 'false'
    try {
      window.localStorage.setItem('obsidian_prism_options', JSON.stringify(themeOptions))
    } catch {}
  }, [themeOptions])

  // Auto-expand settings branch whenever on settings route
  useEffect(() => {
    if (tab === 'settings') {
      setSettingsTreeOpen(true)
    }
  }, [tab])

  // Clean up ?view=files whenever navigating away from cloud tab & sync on browser popstate
  useEffect(() => {
    if (tab !== 'cloud') {
      setCloudView('tasks')
      try {
        const url = new URL(window.location.href)
        if (url.searchParams.has('view')) {
          url.searchParams.delete('view')
          window.history.replaceState(window.history.state, '', url.toString())
        }
      } catch {}
    }
  }, [tab])

  useEffect(() => {
    const onPopState = () => {
      const params = new URLSearchParams(window.location.search)
      setCloudView(params.get('tab') === 'cloud' && params.get('view') === 'files' ? 'files' : 'tasks')
    }
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  const syncCloudViewUrl = useCallback((nextView: CloudSubView) => {
    setCloudView(nextView)
    try {
      const url = new URL(window.location.href)
      if (nextView === 'files') url.searchParams.set('view', 'files')
      else url.searchParams.delete('view')
      window.history.replaceState(window.history.state, '', url.toString())
    } catch {}
  }, [])

  // Close flyout on Escape when collapsed rail flyout is open
  useEffect(() => {
    if (!collapsedFlyoutOpen) return
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        setCollapsedFlyoutOpen(false)
        flyoutTriggerRef.current?.focus()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [collapsedFlyoutOpen])

  // Browser tab close/refresh guard when Settings has unsaved changes
  useEffect(() => {
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      if (settingsDirtyRef.current) {
        e.preventDefault()
        e.returnValue = ''
      }
    }
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [])

  // Cleanup debounce timer on unmount
  useEffect(() => {
    return () => {
      if (optionsPatchTimerRef.current !== null) {
        window.clearTimeout(optionsPatchTimerRef.current)
      }
    }
  }, [])

  const bootApp = useCallback(async (isRetry = false) => {
    if (isRetry) {
      setRetryingBoot(true)
    } else {
      setCheckingAuth(true)
    }
    setBootError(null)

    const [setupRes, meRes, rtRes] = await Promise.allSettled([
      api.setupStatus(),
      api.me(),
      api.themeRuntime(),
    ])

    if (rtRes.status === 'fulfilled' && rtRes.value) {
      const rt = rtRes.value
      if (rt.theme_meta?.name) setThemeBadgeLabel(rt.theme_meta.name)
      setDocsEnabled(rt.docs_enabled === true)
      setRuntimePreview(
        Boolean(rt.effective_theme && rt.active_theme && rt.effective_theme !== rt.active_theme),
      )
      if (rt.theme_options && typeof rt.theme_options === 'object') {
        setThemeOptions((prev) => ({
          density: rt.theme_options?.density === 'compact' ? 'compact' : prev.density,
          reduce_motion:
            typeof rt.theme_options?.reduce_motion === 'boolean'
              ? rt.theme_options.reduce_motion
              : prev.reduce_motion,
          sidebar_collapsed:
            typeof rt.theme_options?.sidebar_collapsed === 'boolean'
              ? rt.theme_options.sidebar_collapsed
              : prev.sidebar_collapsed,
        }))
      }
    }

    // 1. Setup wizard takes precedence when server explicitly says not initialized
    if (setupRes.status === 'fulfilled' && !setupRes.value.initialized) {
      setInitialized(false)
      setUsername(null)
      setCheckingAuth(false)
      setRetryingBoot(false)
      return
    }

    // 2. Authenticated session
    if (meRes.status === 'fulfilled' && meRes.value?.authenticated) {
      setInitialized(true)
      setUsername(meRes.value.username)
      setCheckingAuth(false)
      setRetryingBoot(false)
      return
    }

    // 3. Distinguish 401 unauthorized (normal login flow) from network / 5xx server failure
    const meErr = meRes.status === 'rejected' ? meRes.reason : null
    const setupErr = setupRes.status === 'rejected' ? setupRes.reason : null
    const isMeUnauthorized = meErr instanceof ApiError && meErr.status === 401

    if (isMeUnauthorized || (setupRes.status === 'fulfilled' && setupRes.value.initialized)) {
      setInitialized(true)
      setUsername(null)
      setCheckingAuth(false)
      setRetryingBoot(false)
      return
    }

    // Both failed with non-401 (network down / timeout / 5xx) -> show dedicated outage screen
    const errObj = setupErr || meErr
    const message =
      errObj instanceof Error && errObj.message
        ? errObj.message
        : '无法连接 Telegram-115Bot 控制台服务，请确认服务进程与网络正常。'
    setBootError(message)
    setCheckingAuth(false)
    setRetryingBoot(false)
  }, [])

  // Boot: parallel probe setup/auth/theme runtime
  useEffect(() => {
    setUnauthorizedHandler(() => {
      setUsername(null)
    })
    void bootApp(false)
  }, [bootApp])

  const handleDirtyChange = useCallback((dirty: boolean) => {
    settingsDirtyRef.current = dirty
    setSettingsDirty(dirty)
    if (!dirty) {
      setSettingsSaveBarHeight(0)
    }
  }, [])

  const guardedNavigate = useCallback(
    (
      nextTab: RouteTab,
      nextSection?: SettingsSection,
      replace = false,
      nextTaskFilter?: TaskFilter,
      after?: () => void,
    ) => {
      const leavingDirtySettings =
        tab === 'settings' &&
        settingsDirtyRef.current &&
        (nextTab !== 'settings' || Boolean(nextSection && nextSection !== section))

      if (leavingDirtySettings) {
        setPendingNav({
          tab: nextTab,
          section: nextSection,
          replace,
          taskFilter: nextTaskFilter,
          after,
        })
        return
      }

      navigate(nextTab, nextSection, replace, nextTaskFilter)
      if (after) after()
    },
    [tab, section, navigate],
  )

  const confirmLeaveSettings = () => {
    if (!pendingNav) return
    const target = pendingNav
    settingsDirtyRef.current = false
    setSettingsDirty(false)
    setSettingsSaveBarHeight(0)
    setSettingsDiscardNonce((n) => n + 1)
    setPendingNav(null)
    navigate(target.tab, target.section, target.replace, target.taskFilter)
    if (target.after) target.after()
  }

  const handleRequestQrAuth = useCallback(() => {
    guardedNavigate('dashboard', undefined, false, undefined, () => {
      setAutoOpenQr(true)
    })
  }, [guardedNavigate])

  const handleAutoOpenQrConsumed = useCallback(() => {
    setAutoOpenQr(false)
  }, [])

  const handleColorModeChange = useCallback(
    (next: ThemeMode) => {
      setMode(next)
      if (username) {
        api.patchThemeOptions({ theme_id: 'obsidian-prism', theme_mode: next }).catch(() => {
          toast.error('同步外观模式到服务端失败，已暂存在本地浏览器')
        })
      }
    },
    [setMode, username],
  )

  const handleThemeOptionsChange = useCallback(
    (patch: Partial<ObsidianThemeOptions>) => {
      setThemeOptions((prev) => {
        const next = { ...prev, ...patch }
        if (username) {
          pendingOptionsRef.current = next
          if (optionsPatchTimerRef.current !== null) {
            window.clearTimeout(optionsPatchTimerRef.current)
          }
          optionsPatchTimerRef.current = window.setTimeout(() => {
            const payload = pendingOptionsRef.current
            optionsPatchTimerRef.current = null
            if (!payload) return
            api
              .patchThemeOptions({
                theme_id: 'obsidian-prism',
                options: payload,
              })
              .catch(() => {
                toast.error('同步外观偏好到服务端失败，已保留本地配置')
              })
          }, 250)
        }
        return next
      })
    },
    [username],
  )

  const handleLogout = async () => {
    if (loggingOut) return
    setLoggingOut(true)
    let serverRevoked = false
    try {
      await api.logout()
      serverRevoked = true
    } catch {
      serverRevoked = false
    } finally {
      settingsDirtyRef.current = false
      setSettingsDirty(false)
      setSettingsSaveBarHeight(0)
      clearAccountScopedCaches()
      clearAllClientCache()
      setUsername(null)
      setLoggingOut(false)
      if (serverRevoked) {
        toast.success('已安全退出登录')
      } else {
        toast.warning('本地已清理，但服务端会话吊销未确认，请检查网络后重新登录或再次退出')
      }
    }
  }

  const handleTogglePrivacy = useCallback(() => {
    const next = !privacyMode
    togglePrivacyMode()
    toast.success(
      next
        ? '已开启敏感信息脱敏模式（账号、路径与资源名已打码）'
        : '已关闭敏感信息脱敏模式（已恢复明文显示）',
    )
  }, [privacyMode, togglePrivacyMode])

  const jumpToSetting = useCallback(
    (targetTab: RouteTab, targetSection: SettingsSection | undefined, settingId: string) => {
      guardedNavigate(targetTab, targetSection, false, undefined, () => {
        scrollToSettingAnchor(settingId)
      })
    },
    [guardedNavigate],
  )

  // Command Palette complete index (routes + settings tree + data-setting-id anchors + quick actions)
  const commandItems = useMemo<CommandItem[]>(() => {
    return [
      {
        id: 'nav-dashboard',
        group: '导航页面',
        label: '总览指挥舱',
        breadcrumb: '总览',
        keywords: ['dashboard', 'home', 'status', 'storage', 'quota', '空间', '配额'],
        icon: <LayoutDashboard className="w-4 h-4" />,
        onSelect: () => guardedNavigate('dashboard'),
      },
      {
        id: 'nav-download',
        group: '导航页面',
        label: '添加离线下载',
        breadcrumb: '添加下载',
        keywords: ['download', 'magnet', 'ed2k', 'torrent', '磁力', '上传', '投递'],
        icon: <DownloadCloud className="w-4 h-4" />,
        onSelect: () => guardedNavigate('download'),
      },
      {
        id: 'nav-tasks',
        group: '导航页面',
        label: '统一任务队列',
        breadcrumb: '任务队列',
        keywords: ['tasks', 'queue', 'retry', 'sse', '进度', '队列'],
        icon: <ListTodo className="w-4 h-4" />,
        onSelect: () => guardedNavigate('tasks'),
      },
      {
        id: 'nav-cloud',
        group: '导航页面',
        label: '115 云端离线任务',
        breadcrumb: '115 云端 / 离线任务',
        keywords: ['cloud', '115', 'clear', '云端', '离线'],
        icon: <Cloud className="w-4 h-4" />,
        onSelect: () =>
          guardedNavigate('cloud', undefined, false, undefined, () => {
            syncCloudViewUrl('tasks')
          }),
      },
      {
        id: 'nav-cloud-files-extract',
        group: '导航页面',
        label: '网盘浏览与云端在线解压',
        breadcrumb: '115 云端 / 网盘浏览与云解压',
        keywords: [
          'cloud',
          'files',
          'extract',
          'unzip',
          'archive',
          'zip',
          'rar',
          '7z',
          '网盘浏览',
          '云端在线解压',
          '在线解压',
          '云解压',
          '压缩包',
        ],
        icon: <FolderArchive className="w-4 h-4" />,
        onSelect: () =>
          guardedNavigate('cloud', undefined, false, undefined, () => {
            syncCloudViewUrl('files')
          }),
      },
      {
        id: 'nav-themes',
        group: '导航页面',
        label: '皮肤插件中心',
        breadcrumb: '皮肤中心',
        keywords: ['themes', 'skin', 'appearance', 'store', '外观', '主题', '皮肤'],
        icon: <Palette className="w-4 h-4" />,
        onSelect: () => guardedNavigate('themes'),
      },

      // Settings Sections & Direct Anchors
      {
        id: 'set-auto-retry',
        group: '系统设置',
        label: '自动重试机制与退避上限',
        breadcrumb: '系统设置 / 常规运行',
        keywords: ['auto retry', 'backoff', '重试', '退避'],
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'general', 'auto-retry'),
      },
      {
        id: 'set-notify-tg',
        group: '系统设置',
        label: 'Web/API 完成同步通知 Telegram',
        breadcrumb: '系统设置 / 常规运行',
        keywords: ['notify', 'telegram', '通知'],
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'general', 'notify-tg'),
      },
      {
        id: 'set-default-path',
        group: '系统设置',
        label: '默认下载目录与磁盘配置重载',
        breadcrumb: '系统设置 / 常规运行',
        keywords: ['default path', 'reload', '默认目录', '重载'],
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'general', 'default-save-path'),
      },
      {
        id: 'set-tg-bot',
        group: '系统设置',
        label: 'Telegram Bot Token 与允许用户 ID',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: ['bot token', 'allowed user', 'tg', '热重启'],
        icon: <KeyRound className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'tg-bot'),
      },
      {
        id: 'set-appid-115',
        group: '系统设置',
        label: '115 开放平台 AppID',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: ['115', 'appid', 'open'],
        icon: <KeyRound className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'app-id-115'),
      },
      {
        id: 'set-cloud-extract-cookie',
        group: '系统设置',
        label: '115 云端解压 Cookie / 扫码通道',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: [
          'cookie',
          'extract',
          'unzip',
          'qr',
          'alipaymini',
          'wechatmini',
          'p115',
          '云端解压',
          '在线解压',
          '扫码',
          '凭证',
        ],
        icon: <KeyRound className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'cloud-extract-cookie'),
      },
      {
        id: 'set-mcp-service',
        group: '系统设置',
        label: 'MCP 服务配置（开关 / 权限模式 / Token / 客户端 JSON）',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: [
          'mcp',
          'model context protocol',
          'mcp 服务配置',
          'mcp 权限模式',
          'mcp token',
          'streamable',
          'stdio',
          'claude',
          'cursor',
          'ai',
          '脱敏',
        ],
        icon: <Cpu className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'mcp-service'),
      },
      {
        id: 'set-category-folder',
        group: '系统设置',
        label: '分类下载目录可视化编辑',
        breadcrumb: '系统设置 / 核心凭证',
        keywords: ['category', 'folder', '分类', '目录'],
        icon: <KeyRound className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'core', 'category-folder'),
      },
      {
        id: 'set-clean-policy',
        group: '系统设置',
        label: '垃圾清理开关与体积阈值（50M/100M/200M/400M）',
        breadcrumb: '系统设置 / 媒体与清理',
        keywords: ['clean_policy', 'less_than', '垃圾清理', '体积', '日志级别'],
        icon: <Sparkles className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'media', 'clean-less-than'),
      },
      {
        id: 'set-strm-emby',
        group: '系统设置',
        label: 'STRM 软链与 Emby 刷新通知',
        breadcrumb: '系统设置 / 媒体与清理',
        keywords: ['strm', 'emby', 'cd2', 'mount_root'],
        icon: <Sparkles className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'media', 'strm-emby'),
      },
      {
        id: 'set-debounce-params',
        group: '系统设置',
        label: '消息合并与交互防抖参数',
        breadcrumb: '系统设置 / 媒体与清理',
        keywords: ['debounce', 'merge', 'timeout', '防抖', '合并', '超时', '面板防抖'],
        icon: <Sliders className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'media', 'debounce-params'),
      },
      {
        id: 'set-config-backup',
        group: '系统设置',
        label: 'config.yaml 导出备份与导入迁移',
        breadcrumb: '系统设置 / 配置与实时日志',
        keywords: ['backup', 'export', 'import', 'yaml', '备份', '导入'],
        icon: <FileCode2 className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'backup', 'config-backup'),
      },
      {
        id: 'set-api-key',
        group: '系统设置',
        label: 'REST API 密钥查看与重置',
        breadcrumb: '系统设置 / 配置与实时日志',
        keywords: ['api key', 'rotate', 'curl', '密钥'],
        icon: <FileCode2 className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'backup', 'api-key'),
      },
      {
        id: 'set-password',
        group: '系统设置',
        label: '修改 Web 登录账号与密码',
        breadcrumb: '系统设置 / 配置与实时日志',
        keywords: ['password', 'admin', '改密', '安全'],
        icon: <FileCode2 className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'backup', 'change-password'),
      },
      {
        id: 'set-live-logs',
        group: '系统设置',
        label: '查看实时 SSE 运行日志终端',
        breadcrumb: '系统设置 / 配置与实时日志',
        keywords: ['logs', 'sse', 'terminal', '日志'],
        icon: <FileCode2 className="w-4 h-4" />,
        onSelect: () => jumpToSetting('settings', 'backup', 'live-logs'),
      },
      {
        id: 'set-theme-density',
        group: '皮肤与外观',
        label: '调整界面布局密度与减弱动效',
        breadcrumb: '皮肤中心 / 专属选项',
        keywords: ['density', 'compact', 'comfortable', 'motion', '密度'],
        icon: <Palette className="w-4 h-4" />,
        onSelect: () => jumpToSetting('themes', undefined, 'theme-density'),
      },
      {
        id: 'set-theme-install',
        group: '皮肤与外观',
        label: '安装新皮肤（GitHub / Zip / 商店源）',
        breadcrumb: '皮肤中心 / 安装插件',
        keywords: ['install', 'github', 'zip', 'store', '安装皮肤'],
        icon: <Palette className="w-4 h-4" />,
        onSelect: () => jumpToSetting('themes', undefined, 'theme-install'),
      },

      // Quick Actions
      {
        id: 'act-mode-dark',
        group: '快捷操作',
        label: '切换为深色模式（暗曜）',
        keywords: ['dark', 'theme', '深色', '暗黑'],
        icon: <Moon className="w-4 h-4" />,
        onSelect: () => {
          handleColorModeChange('dark')
          toast.success('已切换为深色模式')
        },
      },
      {
        id: 'act-mode-light',
        group: '快捷操作',
        label: '切换为浅色模式（冰川通透）',
        keywords: ['light', 'theme', '浅色', '明亮'],
        icon: <Sun className="w-4 h-4" />,
        onSelect: () => {
          handleColorModeChange('light')
          toast.success('已切换为浅色模式')
        },
      },
      {
        id: 'act-mode-system',
        group: '快捷操作',
        label: '主题外观跟随操作系统',
        keywords: ['system', 'auto', '跟随系统'],
        icon: <Monitor className="w-4 h-4" />,
        onSelect: () => {
          handleColorModeChange('system')
          toast.success('外观已设为跟随系统')
        },
      },
      {
        id: 'act-qr-auth',
        group: '快捷操作',
        label: '发起 115 开放平台扫码授权',
        keywords: ['qr', '115', 'auth', '扫码'],
        icon: <QrCode className="w-4 h-4" />,
        onSelect: () => handleRequestQrAuth(),
      },
      ...(docsEnabled
        ? [
            {
              id: 'act-swagger',
              group: '快捷操作',
              label: '新标签打开 Swagger API 文档',
              keywords: ['swagger', 'openapi', 'docs', 'api'],
              icon: <ExternalLink className="w-4 h-4" />,
              onSelect: () => window.open('/docs', '_blank', 'noopener,noreferrer'),
            },
          ]
        : []),
      {
        id: 'act-privacy-mode',
        group: '快捷操作',
        label: privacyMode
          ? '关闭敏感信息脱敏 / 隐私模式（恢复明文）'
          : '开启敏感信息脱敏 / 隐私模式（隐藏账号与资源名）',
        keywords: ['privacy', 'mask', 'hide', 'sensitive', '隐私', '脱敏', '打码', '防窥'],
        icon: privacyMode ? <ShieldCheck className="w-4 h-4" /> : <EyeOff className="w-4 h-4" />,
        onSelect: () => handleTogglePrivacy(),
      },
      {
        id: 'act-fallback-default',
        group: '快捷操作',
        label: '切回官方默认安全皮肤 Obsidian Prism（应急逃生门）',
        breadcrumb: '/?theme=obsidian-prism',
        keywords: ['obsidian-prism', 'fallback', 'escape', '回退', '应急', '兜底', '默认皮肤'],
        icon: <LifeBuoy className="w-4 h-4" />,
        onSelect: () => {
          window.location.href = '/?theme=obsidian-prism'
        },
      },
    ]
  }, [guardedNavigate, jumpToSetting, syncCloudViewUrl, handleColorModeChange, handleTogglePrivacy, handleRequestQrAuth, privacyMode, docsEnabled])

  // Breadcrumb generator synchronized with sidebar hierarchy & URL query
  const breadcrumbs = useMemo<Array<{ label: string; onClick?: () => void }>>(() => {
    if (tab === 'settings') {
      const child = SETTINGS_CHILDREN.find((c) => c.id === section)
      return [
        { label: '系统设置', onClick: () => guardedNavigate('settings', 'general') },
        { label: child?.label || '常规运行' },
      ]
    }
    if (tab === 'cloud' && cloudView === 'files') {
      return [
        { label: '115 云端', onClick: () => syncCloudViewUrl('tasks') },
        { label: '网盘浏览与云解压' },
      ]
    }
    const found = PRIMARY_NAV.find((n) => n.id === tab)
    return [{ label: found?.label || '总览' }]
  }, [tab, section, cloudView, guardedNavigate, syncCloudViewUrl])

  const sidebarCollapsed = themeOptions.sidebar_collapsed
  const desktopSaveBarClearance =
    tab === 'settings' && settingsDirty ? Math.max(84, settingsSaveBarHeight + 16) : 16
  const useTopRightForShortSettings =
    !isMobileViewport &&
    tab === 'settings' &&
    settingsDirty &&
    typeof window !== 'undefined' &&
    desktopSaveBarClearance > Math.floor(window.innerHeight * 0.45)
  const toasterPosition = isMobileViewport
    ? 'top-center'
    : useTopRightForShortSettings
    ? 'top-right'
    : 'bottom-right'
  const toasterOffset = isMobileViewport ? 64 : 16

  if (checkingAuth) {
    return (
      <div className="min-h-screen prism-canvas flex items-center justify-center p-6">
        <div className="prism-card prism-card-accent rounded-2xl max-w-xs w-full flex flex-col items-center text-center gap-3">
          <PrismBrandMark size={42} />
          <div className="flex items-center gap-2 text-sm font-semibold" style={{ color: 'var(--text-primary)' }}>
            <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin" style={{ color: 'var(--accent)' }} />
            正在连接控制台…
          </div>
          <p className="text-xs leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
            正在并行核验初始化状态、登录会话与皮肤配置
          </p>
        </div>
      </div>
    )
  }

  if (bootError) {
    return (
      <div className="min-h-screen prism-canvas flex items-center justify-center p-6 relative">
        <div className="fixed top-4 right-4 z-20">
          <ColorModeToggle mode={mode} onChange={handleColorModeChange} />
        </div>
        <div
          role="alert"
          className="prism-card rounded-2xl max-w-md w-full space-y-4 text-center"
          style={{
            borderColor: 'var(--danger-border)',
            boxShadow: 'var(--dock-shadow)',
          }}
        >
          <div
            className="w-12 h-12 rounded-2xl mx-auto flex items-center justify-center"
            style={{
              backgroundColor: 'var(--danger-soft)',
              color: 'var(--danger)',
              border: '1px solid var(--danger-border)',
            }}
          >
            <AlertTriangle className="w-6 h-6" />
          </div>
          <div className="space-y-1.5">
            <h1 className="text-lg font-semibold" style={{ color: 'var(--text-primary)' }}>
              无法连接控制台服务
            </h1>
            <p className="text-xs sm:text-sm leading-relaxed" style={{ color: 'var(--text-secondary)' }}>
              {getPrivacySafeErrorMessage(bootError, '服务连接暂不可用，请检查服务状态后重试', privacyMode)}
            </p>
          </div>
          <div
            className="rounded-xl p-3 text-left text-xs leading-relaxed space-y-1"
            style={{
              backgroundColor: 'var(--bg-subtle)',
              border: '1px solid var(--border-subtle)',
              color: 'var(--text-secondary)',
            }}
          >
            <div>请检查：</div>
            <div>1. Docker 容器或后端 Python 服务是否仍在运行；</div>
            <div>2. 反向代理（Nginx / Caddy / Cloudflare）是否正常转发至后端端口。</div>
          </div>
          <div className="flex items-center justify-center gap-2.5 pt-1">
            <button
              type="button"
              disabled={retryingBoot}
              onClick={() => void bootApp(true)}
              className="prism-btn-primary h-10 min-w-[128px] px-5 rounded-xl text-sm inline-flex items-center justify-center gap-2 disabled:opacity-60"
            >
              <RefreshCw
                data-loading-spinner={retryingBoot ? 'true' : undefined}
                className={`w-4 h-4 ${retryingBoot ? 'animate-spin' : ''}`}
              />
              <span>{retryingBoot ? '重试中…' : '立即重试'}</span>
            </button>
          </div>
        </div>
        <Toaster position={toasterPosition} offset={toasterOffset} richColors theme={resolved} />
      </div>
    )
  }

  if (!initialized) {
    return (
      <MotionConfig reducedMotion={themeOptions.reduce_motion ? 'always' : 'user'}>
        <SetupWizardPage
          colorMode={mode}
          onColorModeChange={handleColorModeChange}
          onComplete={(u) => {
            markAuthSessionActive()
            setInitialized(true)
            setUsername(u)
            toast.success('初始化完成，欢迎使用 Obsidian Prism')
          }}
        />
        <Toaster position={toasterPosition} offset={toasterOffset} richColors theme={resolved} />
      </MotionConfig>
    )
  }

  if (!username) {
    return (
      <MotionConfig reducedMotion={themeOptions.reduce_motion ? 'always' : 'user'}>
        <LoginPage
          colorMode={mode}
          onColorModeChange={handleColorModeChange}
          onSuccess={(u) => {
            markAuthSessionActive()
            setUsername(u)
            toast.success(`欢迎回来，${maskAccount(u, readStoredPrivacyMode())}`)
          }}
        />
        <Toaster position={toasterPosition} offset={toasterOffset} richColors theme={resolved} />
      </MotionConfig>
    )
  }

  return (
    <MotionConfig reducedMotion={themeOptions.reduce_motion ? 'always' : 'user'}>
      <div className="min-h-screen prism-canvas flex flex-col md:flex-row">
        {/* Desktop Left Collapsible Command Rail (240px / 68px) */}
        <aside
          className={`hidden md:flex md:flex-col md:fixed md:inset-y-0 z-30 transition-[width] duration-200 ${
            sidebarCollapsed ? 'md:w-[68px]' : 'md:w-[240px]'
          }`}
          style={{
            backgroundColor: 'var(--bg-surface)',
            borderRight: '1px solid var(--border-subtle)',
          }}
        >
          {/* Brand Header */}
          <div
            className={`prism-sidebar-header h-14 px-3.5 flex items-center ${sidebarCollapsed ? 'justify-center' : 'justify-between'} shrink-0 overflow-hidden transition-[height] duration-150`}
            style={{ borderBottom: '1px solid var(--border-subtle)' }}
          >
            <button
              type="button"
              onClick={() => guardedNavigate('dashboard')}
              className="flex items-center gap-2.5 min-w-0 text-left cursor-pointer active:scale-[0.98] transition-transform"
              title="Telegram-115Bot"
            >
              <PrismBrandMark size={32} />
              {!sidebarCollapsed && (
                <div className="min-w-0 leading-tight">
                  <div className="text-sm font-semibold truncate" style={{ color: 'var(--text-primary)' }}>
                    Telegram-115Bot
                  </div>
                  <div className="text-xs font-mono truncate" style={{ color: 'var(--text-muted)' }}>
                    Obsidian Prism
                  </div>
                </div>
              )}
            </button>
          </div>

          {/* Navigation Tree */}
          <nav aria-label="主侧栏导航" className="prism-sidebar-nav flex-1 p-2.5 space-y-1 overflow-y-auto overflow-x-visible">
            {PRIMARY_NAV.map((item) => {
              const Icon = item.icon
              const active = tab === item.id
              return (
                <button
                  key={item.id}
                  type="button"
                  aria-current={active ? 'page' : undefined}
                  title={sidebarCollapsed ? item.label : undefined}
                  onClick={() => guardedNavigate(item.id)}
                  className={`w-full h-10 rounded-xl text-sm font-medium flex items-center cursor-pointer transition-[background-color,color,transform] duration-150 active:scale-[0.97] ${
                    sidebarCollapsed ? 'justify-center px-0' : 'gap-3 px-3'
                  }`}
                  style={{
                    backgroundColor: active ? 'var(--accent-soft)' : 'transparent',
                    color: active ? 'var(--text-primary)' : 'var(--text-secondary)',
                    border: `1px solid ${active ? 'var(--accent-border)' : 'transparent'}`,
                  }}
                >
                  <Icon className="w-4 h-4 shrink-0" style={{ color: active ? 'var(--accent)' : 'inherit' }} />
                  {!sidebarCollapsed && <span className="truncate">{item.label}</span>}
                </button>
              )
            })}

            {/* Settings Expandable 3-Level Parent & Children */}
            <div
              className="relative"
              onMouseEnter={() => sidebarCollapsed && setCollapsedFlyoutOpen(true)}
              onMouseLeave={() => sidebarCollapsed && setCollapsedFlyoutOpen(false)}
              onFocus={() => sidebarCollapsed && setCollapsedFlyoutOpen(true)}
              onBlur={(e) => {
                if (sidebarCollapsed && !e.currentTarget.contains(e.relatedTarget as Node | null)) {
                  setCollapsedFlyoutOpen(false)
                }
              }}
            >
              <button
                ref={flyoutTriggerRef}
                type="button"
                aria-expanded={sidebarCollapsed ? collapsedFlyoutOpen : settingsTreeOpen}
                aria-haspopup={sidebarCollapsed ? 'menu' : undefined}
                title={sidebarCollapsed ? '系统设置' : undefined}
                onClick={() => {
                  if (sidebarCollapsed) {
                    setCollapsedFlyoutOpen((v) => !v)
                  } else if (tab !== 'settings') {
                    setSettingsTreeOpen(true)
                    guardedNavigate('settings', section)
                  } else {
                    setSettingsTreeOpen((v) => !v)
                  }
                }}
                className={`w-full h-10 rounded-xl text-sm font-medium flex items-center cursor-pointer transition-[background-color,color,transform] duration-150 active:scale-[0.97] ${
                  sidebarCollapsed ? 'justify-center px-0' : 'justify-between px-3'
                }`}
                style={{
                  backgroundColor: tab === 'settings' ? 'var(--accent-soft)' : 'transparent',
                  color: tab === 'settings' ? 'var(--text-primary)' : 'var(--text-secondary)',
                  border: `1px solid ${tab === 'settings' ? 'var(--accent-border)' : 'transparent'}`,
                }}
              >
                <span className="flex items-center gap-3 min-w-0">
                  <Settings
                    className="w-4 h-4 shrink-0"
                    style={{ color: tab === 'settings' ? 'var(--accent)' : 'inherit' }}
                  />
                  {!sidebarCollapsed && <span className="truncate">系统设置</span>}
                </span>
                {!sidebarCollapsed && (
                  <ChevronDown
                    className="w-3.5 h-3.5 shrink-0 transition-transform duration-150"
                    style={{
                      color: 'var(--text-muted)',
                      transform: settingsTreeOpen ? 'rotate(0deg)' : 'rotate(-90deg)',
                    }}
                  />
                )}
              </button>

              {/* Expanded Child Leaf Nodes */}
              {!sidebarCollapsed && settingsTreeOpen && (
                <div
                  className="mt-1 ml-4 pl-3 space-y-0.5"
                  style={{ borderLeft: '1px solid var(--border-subtle)' }}
                >
                  {SETTINGS_CHILDREN.map((child) => {
                    const activeLeaf = tab === 'settings' && section === child.id
                    return (
                      <button
                        key={child.id}
                        type="button"
                        aria-current={activeLeaf ? 'page' : undefined}
                        onClick={() => guardedNavigate('settings', child.id)}
                        className="w-full h-8 px-2.5 rounded-lg text-xs font-medium flex items-center gap-2 cursor-pointer transition-[background-color,color,transform] duration-150 active:scale-[0.97] text-left"
                        style={{
                          backgroundColor: activeLeaf ? 'var(--bg-subtle)' : 'transparent',
                          color: activeLeaf ? 'var(--accent)' : 'var(--text-secondary)',
                        }}
                      >
                        <span
                          className="w-1.5 h-1.5 rounded-full shrink-0"
                          style={{
                            backgroundColor: activeLeaf ? 'var(--accent)' : 'var(--border-control)',
                          }}
                        />
                        <span className="truncate">{child.label}</span>
                      </button>
                    )
                  })}
                </div>
              )}

              {/* Collapsed Icon Rail Hover / Focus / Click Flyout for 3-Level Settings Menu */}
              {sidebarCollapsed && collapsedFlyoutOpen && (
                <div
                  role="menu"
                  aria-label="系统设置子菜单"
                  className="absolute left-full top-0 pl-2 z-50"
                  style={{ minWidth: '196px' }}
                >
                  <div
                    className="rounded-xl p-1.5 space-y-0.5"
                    style={{
                      backgroundColor: 'var(--bg-elevated)',
                      border: '1px solid var(--border-control)',
                      boxShadow: 'var(--dock-shadow)',
                    }}
                  >
                    <div
                      className="px-2.5 py-1.5 text-xs font-semibold"
                      style={{ color: 'var(--text-secondary)' }}
                    >
                      系统设置
                    </div>
                    {SETTINGS_CHILDREN.map((child) => {
                      const ChildIcon = child.icon
                      const activeLeaf = tab === 'settings' && section === child.id
                      return (
                        <button
                          key={child.id}
                          type="button"
                          role="menuitem"
                          aria-current={activeLeaf ? 'page' : undefined}
                          onClick={() => {
                            setCollapsedFlyoutOpen(false)
                            guardedNavigate('settings', child.id)
                          }}
                          className="w-full h-8 px-2.5 rounded-lg text-xs font-medium flex items-center gap-2 cursor-pointer transition-[background-color,color,transform] duration-150 active:scale-[0.97] text-left"
                          style={{
                            backgroundColor: activeLeaf ? 'var(--accent-soft)' : 'transparent',
                            color: activeLeaf ? 'var(--accent)' : 'var(--text-primary)',
                          }}
                        >
                          <ChildIcon className="w-3.5 h-3.5 shrink-0" />
                          <span>{child.label}</span>
                        </button>
                      )
                    })}
                  </div>
                </div>
              )}
            </div>
          </nav>

          {/* Rail Footer */}
          <div
            className="p-2.5 space-y-1.5 shrink-0"
            style={{ borderTop: '1px solid var(--border-subtle)' }}
          >
            {!sidebarCollapsed && docsEnabled && (
              <a
                href="/docs"
                target="_blank"
                rel="noreferrer"
                className="w-full h-8 px-3 rounded-lg text-xs flex items-center justify-between transition-colors prism-row-hover"
                style={{ color: 'var(--text-secondary)' }}
              >
                <span>Swagger API 文档</span>
                <ExternalLink className="w-3.5 h-3.5" style={{ color: 'var(--text-muted)' }} />
              </a>
            )}

            <div className={`flex items-center ${sidebarCollapsed ? 'flex-col gap-1.5' : 'justify-between px-2 py-1'}`}>
              {!sidebarCollapsed && (
                <span className="text-xs font-mono truncate" style={{ color: 'var(--text-secondary)' }}>
                  {loggingOut ? '退出中…' : privacyMode ? maskAccount(username) : username}
                </span>
              )}
              <div className="flex items-center gap-1">
                <button
                  type="button"
                  onClick={() => handleThemeOptionsChange({ sidebar_collapsed: !sidebarCollapsed })}
                  className="p-1.5 rounded-lg cursor-pointer transition-transform active:scale-[0.97]"
                  style={{ color: 'var(--text-secondary)' }}
                  title={sidebarCollapsed ? '展开侧栏' : '折叠侧栏'}
                  aria-label={sidebarCollapsed ? '展开侧栏' : '折叠侧栏'}
                >
                  {sidebarCollapsed ? <PanelLeftOpen className="w-4 h-4" /> : <PanelLeftClose className="w-4 h-4" />}
                </button>
                <button
                  type="button"
                  disabled={loggingOut}
                  onClick={() => void handleLogout()}
                  className="p-1.5 rounded-lg cursor-pointer transition-transform active:scale-[0.97] disabled:opacity-50"
                  style={{ color: 'var(--text-secondary)' }}
                  title={loggingOut ? '退出中…' : '退出登录'}
                  aria-label={loggingOut ? '退出中' : '退出登录'}
                >
                  {loggingOut ? (
                    <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin" style={{ color: 'var(--accent)' }} />
                  ) : (
                    <LogOut className="w-4 h-4" />
                  )}
                </button>
              </div>
            </div>
          </div>
        </aside>

        {/* Main Workspace Container */}
        <div
          className={`flex-1 flex flex-col min-w-0 transition-[padding] duration-200 ${
            sidebarCollapsed ? 'md:pl-[68px]' : 'md:pl-[240px]'
          }`}
        >
          {/* Desktop Sticky Frosted Command Bar */}
          <header
            ref={desktopHeaderRef}
            className="prism-desktop-header hidden md:flex sticky top-0 z-25 h-14 px-6 items-center justify-between gap-4 backdrop-blur-md shrink-0 transition-[height,padding] duration-150"
            style={{
              backgroundColor: 'var(--bg-glass)',
              borderBottom: '1px solid var(--border-subtle)',
              backdropFilter: 'blur(12px)',
              WebkitBackdropFilter: 'blur(12px)',
            }}
          >
            {/* Full Clickable Breadcrumb */}
            <nav aria-label="面包屑导航" className="flex items-center gap-1.5 text-sm min-w-0">
              {breadcrumbs.map((crumb, idx) => {
                const isLast = idx === breadcrumbs.length - 1
                return (
                  <React.Fragment key={idx}>
                    {idx > 0 && <ChevronRight className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--text-muted)' }} />}
                    {crumb.onClick && !isLast ? (
                      <button
                        type="button"
                        onClick={crumb.onClick}
                        className="font-medium hover:underline truncate cursor-pointer"
                        style={{ color: 'var(--text-secondary)' }}
                      >
                        {crumb.label}
                      </button>
                    ) : (
                      <span
                        aria-current={isLast ? 'page' : undefined}
                        className="font-semibold truncate"
                        style={{ color: 'var(--text-primary)' }}
                      >
                        {crumb.label}
                      </span>
                    )}
                  </React.Fragment>
                )
              })}
            </nav>

            {/* Right Controls: Cmd+K Pill + 3-State Theme Switcher + Privacy + Active Skin Badge */}
            <div className="flex items-center gap-2 sm:gap-2.5 shrink-0">
              <button
                type="button"
                onClick={() => setCmdOpen(true)}
                aria-label="搜索或执行命令"
                title="搜索或执行命令 (⌘K)"
                className="h-8 px-2.5 lg:px-3 rounded-xl flex items-center justify-center gap-2.5 text-xs cursor-pointer transition-[border-color,transform] duration-150 active:scale-[0.97]"
                style={{
                  backgroundColor: 'var(--bg-subtle)',
                  border: '1px solid var(--border-control)',
                  color: 'var(--text-secondary)',
                }}
              >
                <Search className="w-3.5 h-3.5 shrink-0" style={{ color: 'var(--accent)' }} />
                <span className="hidden lg:inline">搜索或执行命令…</span>
                <kbd
                  className="hidden lg:inline px-1.5 py-0.5 text-xs font-mono rounded"
                  style={{
                    backgroundColor: 'var(--bg-elevated)',
                    color: 'var(--text-secondary)',
                    border: '1px solid var(--border-subtle)',
                  }}
                >
                  ⌘K
                </kbd>
              </button>

              <ColorModeToggle mode={mode} onChange={handleColorModeChange} />

              <PrivacyModeToggle
                privacyMode={privacyMode}
                onToggle={handleTogglePrivacy}
                variant="pill"
              />

              <button
                type="button"
                onClick={() => guardedNavigate('themes')}
                className="h-8 px-2.5 rounded-xl text-xs font-medium inline-flex items-center gap-1.5 cursor-pointer transition-transform active:scale-[0.97]"
                style={{
                  backgroundColor: isPreviewMode ? 'var(--warning-soft)' : 'var(--accent-soft)',
                  color: isPreviewMode ? 'var(--warning)' : 'var(--accent)',
                  border: `1px solid ${isPreviewMode ? 'var(--warning-border)' : 'var(--accent-border)'}`,
                }}
                title="管理皮肤插件"
              >
                <Palette className="w-3.5 h-3.5" />
                <span className="hidden lg:inline">{isPreviewMode ? `预览: ${themeBadgeLabel}` : themeBadgeLabel}</span>
              </button>
            </div>
          </header>

          {/* Mobile Sticky Frosted Header */}
          <header
            ref={mobileHeaderRef}
            className="prism-mobile-header md:hidden sticky top-0 z-30 h-14 px-2.5 sm:px-3.5 flex items-center justify-between gap-1.5 backdrop-blur-md transition-[height] duration-150"
            style={{
              backgroundColor: 'var(--bg-glass)',
              borderBottom: '1px solid var(--border-subtle)',
              backdropFilter: 'blur(12px)',
              WebkitBackdropFilter: 'blur(12px)',
            }}
          >
            <div className="flex items-center gap-1.5 sm:gap-2 min-w-0 flex-1">
              <PrismBrandMark size={28} />
              <span
                aria-current="page"
                className="text-sm font-semibold truncate"
                style={{ color: 'var(--text-primary)' }}
              >
                {breadcrumbs[breadcrumbs.length - 1]?.label || '115Bot'}
              </span>
            </div>

            <div className="prism-mobile-header-actions flex items-center gap-0.5 sm:gap-1 shrink-0">
              <button
                type="button"
                onClick={() => setCmdOpen(true)}
                aria-label="打开命令面板"
                className="w-11 h-11 rounded-xl inline-flex items-center justify-center shrink-0 active:scale-[0.97] transition-transform"
              >
                <span
                  className="w-9 h-9 rounded-xl flex items-center justify-center"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-control)',
                    color: 'var(--accent)',
                  }}
                >
                  <Search className="w-4 h-4" />
                </span>
              </button>
              {/* QA P1-3 & P1-UI01: Collapse 3-state ColorModeToggle into a single 44x44px hit-area cycling button on <640px narrow phones */}
              <button
                type="button"
                onClick={() => {
                  const next = mode === 'light' ? 'dark' : mode === 'dark' ? 'system' : 'light'
                  handleColorModeChange(next)
                }}
                aria-label={`切换外观模式（当前：${mode === 'light' ? '浅色' : mode === 'dark' ? '深色' : '跟随系统'}）`}
                title={`点击切换浅/深/系统（当前：${mode === 'light' ? '浅色' : mode === 'dark' ? '深色' : '跟随系统'}）`}
                className="sm:hidden w-11 h-11 rounded-xl inline-flex items-center justify-center shrink-0 active:scale-[0.97] transition-transform"
              >
                <span
                  className="w-9 h-9 rounded-xl flex items-center justify-center"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-control)',
                    color: 'var(--accent)',
                  }}
                >
                  {mode === 'light' ? (
                    <Sun className="w-4 h-4" />
                  ) : mode === 'dark' ? (
                    <Moon className="w-4 h-4" />
                  ) : (
                    <Monitor className="w-4 h-4" />
                  )}
                </span>
              </button>
              <div className="hidden sm:inline-flex">
                <ColorModeToggle mode={mode} onChange={handleColorModeChange} />
              </div>
              <PrivacyModeToggle
                privacyMode={privacyMode}
                onToggle={handleTogglePrivacy}
                variant="icon"
              />
              <button
                type="button"
                disabled={loggingOut}
                onClick={() => void handleLogout()}
                aria-label={loggingOut ? '退出中' : '退出登录'}
                className="w-11 h-11 rounded-xl inline-flex items-center justify-center shrink-0 active:scale-[0.97] transition-transform disabled:opacity-50"
              >
                <span
                  className="w-9 h-9 rounded-xl flex items-center justify-center"
                  style={{
                    backgroundColor: 'var(--bg-subtle)',
                    border: '1px solid var(--border-control)',
                    color: 'var(--text-secondary)',
                  }}
                >
                  {loggingOut ? (
                    <Loader2 data-loading-spinner="true" className="w-4 h-4 animate-spin" style={{ color: 'var(--accent)' }} />
                  ) : (
                    <LogOut className="w-4 h-4" />
                  )}
                </span>
              </button>
            </div>
          </header>

          {/* Page Content Area */}
          <main className="prism-main flex-1 w-full max-w-[1280px] mx-auto px-4 sm:px-6 lg:px-8 py-5 sm:py-7 safe-content-pb md:pb-10">
            <Suspense fallback={<PageSkeletonFallback />}>
              {tab === 'dashboard' && (
                <DashboardPage
                  onNavigate={guardedNavigate}
                  autoOpenQr={autoOpenQr}
                  onAutoOpenQrConsumed={handleAutoOpenQrConsumed}
                  docsEnabled={docsEnabled}
                />
              )}
              {tab === 'download' && (
                <DownloadPage
                  onNavigate={guardedNavigate}
                  onRequestQrAuth={handleRequestQrAuth}
                />
              )}
              {tab === 'tasks' && (
                <TasksPage
                  initialFilter={taskFilter}
                  onFilterChange={(nextFilter) => navigate('tasks', undefined, true, nextFilter)}
                />
              )}
              {tab === 'cloud' && (
                <CloudPage
                  view={cloudView}
                  onViewChange={syncCloudViewUrl}
                  onNavigate={guardedNavigate}
                  onRequestQrAuth={handleRequestQrAuth}
                />
              )}
              {tab === 'themes' && (
                <ThemesPage
                  themeOptions={themeOptions}
                  onThemeOptionsChange={handleThemeOptionsChange}
                />
              )}
              {tab === 'settings' && (
                <SettingsPage
                  section={section}
                  onSectionChange={(sec) => guardedNavigate('settings', sec)}
                  docsEnabled={docsEnabled}
                  onDirtyChange={handleDirtyChange}
                  onSaveBarHeightChange={setSettingsSaveBarHeight}
                  onUsernameChange={(nextUser) => {
                    setUsername((prev) => (prev ? nextUser : prev))
                  }}
                  discardSignal={settingsDiscardNonce}
                />
              )}
            </Suspense>
          </main>
        </div>

        {/* Mobile Bottom Safe Area Navigation Bar (6 tabs, >= 50px touch target; 44px compact in short landscape) */}
        <nav
          aria-label="底部主导航"
          className="prism-mobile-bottom-nav md:hidden fixed bottom-0 inset-x-0 z-40 backdrop-blur-md safe-pb transition-[height,padding] duration-150"
          style={{
            backgroundColor: 'var(--bg-glass)',
            borderTop: '1px solid var(--border-subtle)',
            backdropFilter: 'blur(12px)',
            WebkitBackdropFilter: 'blur(12px)',
          }}
        >
          <div className="prism-mobile-bottom-grid grid grid-cols-6">
            {PRIMARY_NAV.map((item) => {
              const Icon = item.icon
              const active = tab === item.id
              return (
                <button
                  key={item.id}
                  type="button"
                  aria-current={active ? 'page' : undefined}
                  aria-label={item.label}
                  title={item.label}
                  onClick={() => guardedNavigate(item.id)}
                  className="prism-mobile-nav-item min-h-[50px] flex flex-col items-center justify-center gap-0.5 text-xs font-medium transition-colors active:scale-[0.96]"
                  style={{ color: active ? 'var(--accent)' : 'var(--text-secondary)' }}
                >
                  <Icon className="w-[18px] h-[18px]" />
                  <span className="prism-mobile-nav-label">{item.shortLabel}</span>
                </button>
              )
            })}
            <button
              type="button"
              aria-current={tab === 'settings' ? 'page' : undefined}
              aria-label="系统设置"
              title="系统设置"
              onClick={() => guardedNavigate('settings', section)}
              className="prism-mobile-nav-item min-h-[50px] flex flex-col items-center justify-center gap-0.5 text-xs font-medium transition-colors active:scale-[0.96]"
              style={{ color: tab === 'settings' ? 'var(--accent)' : 'var(--text-secondary)' }}
            >
              <Settings className="w-[18px] h-[18px]" />
              <span className="prism-mobile-nav-label">设置</span>
            </button>
          </div>
        </nav>

        {/* Unsaved settings guard modal */}
        <DangerConfirmModal
          open={Boolean(pendingNav)}
          title="存在尚未保存的配置更改"
          description="当前系统设置中有未保存的修改。如果现在离开，未保存的更改将被丢弃。"
          confirmLabel="放弃更改并离开"
          cancelLabel="留在当前页"
          tone="warning"
          onConfirm={confirmLeaveSettings}
          onCancel={() => setPendingNav(null)}
        />

        {/* Native Accessible Cmd+K Command Palette */}
        <CommandPalette open={cmdOpen} onOpenChange={setCmdOpen} items={commandItems} />

        {/* Responsive Sonner Toaster: Desktop bottom-right with dynamic viewport-clearance save-bar avoidance, Tablet/Mobile top-center below header */}
        <Toaster
          position={toasterPosition}
          offset={
            isMobileViewport
              ? { top: topNavClearance, left: 12, right: 12 }
              : useTopRightForShortSettings
              ? { top: topNavClearance, right: 16 }
              : {
                  bottom: desktopSaveBarClearance,
                  right: 16,
                }
          }
          mobileOffset={{ top: topNavClearance, left: 12, right: 12 }}
          richColors
          theme={resolved}
        />
      </div>
    </MotionConfig>
  )
}
