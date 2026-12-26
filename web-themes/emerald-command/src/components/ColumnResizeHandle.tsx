import React from 'react'

interface ColumnResizeHandleProps {
  label: string
  currentWidth?: number
  minWidth: number
  maxWidth: number
  isResizing?: boolean
  onPointerDown: (e: React.PointerEvent<HTMLDivElement>) => void
  onDoubleClick: () => void
  onKeyDown: (e: React.KeyboardEvent<HTMLDivElement>) => void
}

export function ColumnResizeHandle({
  label,
  currentWidth,
  minWidth,
  maxWidth,
  isResizing = false,
  onPointerDown,
  onDoubleClick,
  onKeyDown,
}: ColumnResizeHandleProps) {
  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={`调节「${label}」列宽（双击复位默认宽度）`}
      aria-valuemin={minWidth}
      aria-valuemax={maxWidth}
      aria-valuenow={currentWidth}
      tabIndex={0}
      data-resizing={isResizing ? 'true' : undefined}
      title={`拖拽调节「${label}」列宽，双击复位默认宽度`}
      onPointerDown={onPointerDown}
      onDoubleClick={(e) => {
        e.preventDefault()
        e.stopPropagation()
        onDoubleClick()
      }}
      onKeyDown={onKeyDown}
      onClick={(e) => e.stopPropagation()}
      className="em-col-resize-handle"
    >
      <span className="em-col-resize-bar" aria-hidden="true" />
    </div>
  )
}
