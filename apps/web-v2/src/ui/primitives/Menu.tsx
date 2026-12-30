import { useState, type ReactNode } from 'react'
import { Menu as BaseMenu } from '@base-ui/react/menu'
import { cx } from './utils'
type MenuItem = { label: ReactNode; onSelect?: () => void; disabled?: boolean }
export function Menu({ label, items, className }: { label: ReactNode; items: MenuItem[]; className?: string }) { const [open, setOpen] = useState(false); return <BaseMenu.Root open={open} onOpenChange={setOpen}><span className="v2-menu-wrap"><BaseMenu.Trigger className={cx('v2-button', className)}>{label}</BaseMenu.Trigger>{open ? <div role="menu" className="v2-menu">{items.map((item, index) => <button key={index} type="button" role="menuitem" disabled={item.disabled} className="v2-menu-item" onClick={() => { item.onSelect?.(); setOpen(false) }}>{item.label}</button>)}</div> : null}</span></BaseMenu.Root> }
