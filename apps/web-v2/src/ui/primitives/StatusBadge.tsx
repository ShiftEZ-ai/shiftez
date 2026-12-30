import type React from 'react'
import { cx } from './utils'
export function StatusBadge({ status, children, className }: { status: 'ok' | 'warn' | 'err' | 'info' | 'neutral'; children: React.ReactNode; className?: string }) { return <span className={cx('v2-status', `v2-status-${status}`, className)}>{children}</span> }
