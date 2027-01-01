import { useState, type ReactNode } from 'react'
import { Popover as BasePopover } from '@base-ui/react/popover'
import { cx } from './utils'
export function Popover({ label, children, className }: { label: ReactNode; children: ReactNode; className?: string }) { const [open, setOpen] = useState(false); return <BasePopover.Root open={open} onOpenChange={setOpen}><span className="v2-popover-wrap"><BasePopover.Trigger className={cx('v2-button', className)}>{label}</BasePopover.Trigger>{open ? <div role="dialog" className="v2-popover">{children}</div> : null}</span></BasePopover.Root> }
