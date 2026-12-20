import type { ReactNode } from 'react'

export function Icon({ name, size = 18 }: { name: string; size?: number }) {
  const paths: Record<string, ReactNode> = {
    overview: (
      <>
        <rect x="3" y="3" width="7.5" height="7.5" rx="2" />
        <rect x="13.5" y="3" width="7.5" height="7.5" rx="2" />
        <rect x="3" y="13.5" width="7.5" height="7.5" rx="2" />
        <rect x="13.5" y="13.5" width="7.5" height="7.5" rx="2" />
      </>
    ),
    upload: <path d="M12 15V4m0 0-4.5 4.5M12 4l4.5 4.5M4 15.5V18a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2.5" />,
    positions: (
      <>
        <rect x="3" y="6" width="18" height="14" rx="2" />
        <path d="M7 6V5a2 2 0 0 1 2-2h6a2 2 0 0 1 2 2v1M3 11.5h18" />
        <path d="M15.5 15.5h2.5" />
      </>
    ),
    analytics: (
      <>
        <path d="M3.5 19.5h17" />
        <path d="M5.5 15.5 10 11l3.5 2.5L19 7" />
        <path d="M15 7h4v4" />
      </>
    ),
    calendar: (
      <>
        <rect x="3.5" y="4.5" width="17" height="16" rx="2" />
        <path d="M8 2.5v4M16 2.5v4M3.5 9.5h17" />
        <path d="M8 14h3m2 0h3M8 17.5h2" />
      </>
    ),
    trades: (
      <>
        <path d="M4 7.5h15m0 0-3.5-3.5M19 7.5 15.5 11" />
        <path d="M20 16.5H5m0 0 3.5-3.5M5 16.5 8.5 20" />
      </>
    ),
    news: (
      <>
        <path d="M4 5.5A1.5 1.5 0 0 1 5.5 4h11A1.5 1.5 0 0 1 18 5.5V19a1 1 0 0 1-1 1H6a2 2 0 0 1-2-2V5.5Z" />
        <path d="M18 8h1.5A1.5 1.5 0 0 1 21 9.5V18a2 2 0 0 1-2 2h-2" />
        <path d="M7.5 8.5h7M7.5 12h7M7.5 15.5h4.5" />
      </>
    ),
    settings: (
      <>
        <circle cx="12" cy="12" r="3.2" />
        <path d="M12 2.75v2.1m0 14.3v2.1M4.75 12H2.75m18.5 0h-2m-1.88-6.48-1.48 1.48m-9.9 9.9-1.48 1.48m0-12.86 1.48 1.48m9.9 9.9 1.48 1.48" />
      </>
    ),
    arrow: <path d="M5 12h14m-5-5 5 5-5 5" />,
    refresh: <path d="M20 8a8 8 0 0 0-14-3L3 8m0-5v5h5M4 16a8 8 0 0 0 14 3l3-3m0 5v-5h-5" />,
    download: <path d="M12 3.5v12m0 0-4.5-4.5m4.5 4.5 4.5-4.5M4 17.5V19a1.5 1.5 0 0 0 1.5 1.5h13A1.5 1.5 0 0 0 20 19v-1.5" />,
  }
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {paths[name] ?? paths.overview}
    </svg>
  )
}

export function Card({ children, className = '' }: { children: ReactNode; className?: string }) {
  return <section className={`card ${className}`}>{children}</section>
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="empty">
      <Icon name="positions" size={36} />
      <h3>{title}</h3>
      <p>{children}</p>
    </div>
  )
}
