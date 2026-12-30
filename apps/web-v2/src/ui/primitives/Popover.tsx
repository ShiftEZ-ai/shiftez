import { useState, type ReactNode } from 'react'
import { cx } from './utils'
export function Popover({ label, children, className }: { label: ReactNode; children: ReactNode; className?: string }) { const [open, setOpen] = useState(false); return <span className="v2-popover-wrap"><button type="button" className={cx('v2-button', className)} aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(value => !value)}>{label}</button>{open ? <div role="dialog" className="v2-popover">{children}</div> : null}</span> }
