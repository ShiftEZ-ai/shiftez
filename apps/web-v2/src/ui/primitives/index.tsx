import React from 'react'
import { useState } from 'react'
export { Button } from './Button'
export { Input } from './Input'
export { Textarea } from './Textarea'
export { Checkbox } from './Checkbox'
export { Switch } from './Switch'
export { StatusBadge } from './StatusBadge'
export { Dialog } from './Dialog'
export { Popover } from './Popover'
export { Menu } from './Menu'
export { Tooltip } from './Tooltip'
export { HelpPopover } from './HelpPopover'
export { Select } from './Select'
export { Combobox } from './Combobox'
export { Tabs } from './Tabs'
export { ToastTray } from './ToastTray'
export { Separator } from './Separator'
export { cx } from './utils'
import { cx } from './utils'
import { Button } from './Button'
export type { Toast } from './ToastTray'
export function ArmedConfirm({ children, onConfirm, label = 'Confirm' }: { children: React.ReactNode; onConfirm: () => void; label?: string }) { const [armed, setArmed] = React.useState(false); return <Button aria-label={armed ? label : undefined} onClick={() => armed ? (onConfirm(), setArmed(false)) : setArmed(true)}>{armed ? label : children}</Button> }
export function UnsavedGuard({ dirty, children, message = 'You have unsaved changes.' }: { dirty: boolean; children: React.ReactNode; message?: string }) { React.useEffect(() => { if (!dirty) return; const fn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = message }; window.addEventListener('beforeunload', fn); return () => window.removeEventListener('beforeunload', fn) }, [dirty, message]); return <>{children}</> }
export function DesktopNotice({ children = 'This area is available on a larger screen.' }: { children?: React.ReactNode }) { return <div className="v2-desktop-notice" role="note">{children}</div> }
export function Legend({ items, max = 6 }: { items: Array<{ label: string; color?: string }>; max?: number }) { const visible = items.slice(0, max); const extra = Math.max(0, items.length - visible.length); return <div className="v2-legend" data-lg={items.length}>{visible.map((item, index) => <span key={index} className="v2-legend-item"><i aria-hidden="true" className={cx('v2-legend-dot', item.color)} />{item.label}</span>)}{extra ? <span>+{extra}</span> : null}</div> }
export function Bdi({ children, ...props }: React.HTMLAttributes<HTMLElement>) { return <bdi {...props}>{children}</bdi> }
