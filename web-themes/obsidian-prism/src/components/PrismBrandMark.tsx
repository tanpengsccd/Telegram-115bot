import React from 'react'

interface Props {
  size?: number
}

export function PrismBrandMark({ size = 34 }: Props) {
  return (
    <div
      className="rounded-xl flex items-center justify-center shrink-0"
      style={{
        width: size,
        height: size,
        backgroundColor: 'var(--bg-subtle)',
        border: '1px solid var(--accent-border)',
      }}
    >
      <svg
        width={Math.round(size * 0.58)}
        height={Math.round(size * 0.58)}
        viewBox="0 0 24 24"
        fill="none"
        aria-hidden="true"
      >
        <path
          d="M12 2.5L21 12L12 21.5L3 12L12 2.5Z"
          stroke="var(--accent)"
          strokeWidth="1.8"
          strokeLinejoin="round"
        />
        <path
          d="M12 6.8L16.8 12L12 17.2L7.2 12L12 6.8Z"
          fill="var(--accent)"
          fillOpacity="0.28"
        />
        <circle cx="12" cy="12" r="2" fill="var(--accent)" />
      </svg>
    </div>
  )
}
