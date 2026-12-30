import { useState, type ReactNode } from 'react'
import { cx } from './utils'
type MenuItem = { label: ReactNode; onSelect?: () => void; disabled?: boolean }
export function Menu({ label, items, className }: { label: ReactNode; items: MenuItem[]; className?: string }) { const [open, setOpen] = useState(false); return <span className="v2-menu-wrap"><button type="button" className={cx('v2-button', className)} aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(value => !value)}>{label}</button>{open ? <div role="menu" className="v2-menu">{items.map((item, index) => <button key={index} type="button" role="menuitem" disabled={item.disabled} className="v2-menu-item" onClick={() => { item.onSelect?.(); setOpen(false) }}>{item.label}</button>)}</div> : null}</span> }
