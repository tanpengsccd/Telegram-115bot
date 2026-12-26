import React from 'react'
import { Sun, Moon, Monitor } from 'lucide-react'
import type { ThemeMode } from '@shared/api/client'
import { SegmentedControl } from '@shared/components/SegmentedControl'

interface Props {
  mode: ThemeMode
  onChange: (next: ThemeMode) => void
  iconOnly?: boolean
}

export function ColorModeToggle({ mode, onChange, iconOnly = true }: Props) {
  return (
    <SegmentedControl<ThemeMode>
      ariaLabel="主题外观模式"
      value={mode}
      onChange={onChange}
      size="sm"
      iconOnly={iconOnly}
      options={[
        { value: 'light', label: '浅色', title: '浅色模式', icon: <Sun className="w-3.5 h-3.5" /> },
        { value: 'dark', label: '深色', title: '深色模式', icon: <Moon className="w-3.5 h-3.5" /> },
        { value: 'system', label: '系统', title: '跟随系统', icon: <Monitor className="w-3.5 h-3.5" /> },
      ]}
    />
  )
}
