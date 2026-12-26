import React from 'react'

interface Props {
  size?: number
}

/**
 * Faceted Emerald Diamond mark symbolizing high-precision telemetry & botanical clarity.
 */
export function EmeraldBrandMark({ size = 32 }: Props) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 40 40"
      fill="none"
      aria-hidden="true"
      className="shrink-0"
    >
      <rect
        x="1"
        y="1"
        width="38"
        height="38"
        rx="10"
        fill="var(--accent-solid)"
      />
      <rect
        x="2"
        y="2"
        width="36"
        height="36"
        rx="9"
        stroke="var(--accent-border)"
        strokeOpacity="0.45"
        strokeWidth="1.2"
      />
      <path
        d="M20 7.5L32.5 20L20 32.5L7.5 20L20 7.5Z"
        fill="rgba(255,255,255,0.16)"
        stroke="var(--accent-solid-fg)"
        strokeWidth="2"
        strokeLinejoin="round"
      />
      <path
        d="M20 13.5L26.5 20L20 26.5L13.5 20L20 13.5Z"
        fill="var(--accent-solid-fg)"
      />
      <path
        d="M20 17L23 20L20 23L17 20L20 17Z"
        fill="var(--accent-solid)"
      />
    </svg>
  )
}
