import React, {forwardRef, useEffect, useId, useRef, useState} from 'react'

export function cx(...parts: Array<string | undefined | false | null>) { return parts.filter(Boolean).join(' ') }

type ButtonProps = React.ButtonHTMLAttributes<HTMLButtonElement> & { busy?: boolean; disabledWhy?: string; variant?: 'primary'|'secondary'|'ghost'|'danger'|'outline' }
export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button({busy, disabled, disabledWhy, variant, children, className, ...props}, ref) {
  const reasonId = useId()
  const isDisabled = Boolean(disabled || busy)
  return <>
    <button ref={ref} type={props.type ?? 'button'} {...props} disabled={isDisabled} aria-busy={busy || undefined} aria-describedby={isDisabled && disabledWhy ? reasonId : props['aria-describedby']} className={cx('v2-button', variant && `v2-button-${variant}`, className)}>{children}</button>
    {isDisabled && disabledWhy ? <span id={reasonId} className="v2-sr-only">{disabledWhy}</span> : null}
  </>
})

export const Input = forwardRef<HTMLInputElement, React.InputHTMLAttributes<HTMLInputElement>>(function Input({className, ...props}, ref) { return <input ref={ref} className={cx('v2-input', className)} {...props}/> })
export const Textarea = forwardRef<HTMLTextAreaElement, React.TextareaHTMLAttributes<HTMLTextAreaElement>>(function Textarea({className, ...props}, ref) { return <textarea ref={ref} className={cx('v2-input v2-textarea', className)} {...props}/> })

export function Checkbox({label, className, ...props}: React.InputHTMLAttributes<HTMLInputElement> & {label?: React.ReactNode}) { return <label className={cx('v2-check', className)}><input type="checkbox" {...props}/>{label ? <span>{label}</span> : null}</label> }
export function Switch({label, className, ...props}: React.InputHTMLAttributes<HTMLInputElement> & {label?: React.ReactNode}) { return <label className={cx('v2-switch', className)}><input type="checkbox" role="switch" {...props}/><span aria-hidden="true" className="v2-switch-track"/><span>{label}</span></label> }

export function StatusBadge({status, children, className}: {status: 'ok'|'warn'|'err'|'info'|'neutral'; children: React.ReactNode; className?: string}) { return <span className={cx('v2-status', `v2-status-${status}`, className)}>{children}</span> }

export function Dialog({open, onOpenChange, title, children, className}: {open: boolean; onOpenChange?: (open: boolean) => void; title?: React.ReactNode; children: React.ReactNode; className?: string}) {
  const titleId = useId()
  useEffect(() => { if (!open) return; const close = (e: KeyboardEvent) => e.key === 'Escape' && onOpenChange?.(false); document.addEventListener('keydown', close); return () => document.removeEventListener('keydown', close) }, [open, onOpenChange])
  if (!open) return null
  return <div className="v2-dialog-backdrop" role="presentation" onMouseDown={(e) => e.target === e.currentTarget && onOpenChange?.(false)}><section role="dialog" aria-modal="true" aria-labelledby={title ? titleId : undefined} className={cx('v2-dialog', className)}>{title ? <h2 id={titleId}>{title}</h2> : null}{children}</section></div>
}

export function Popover({label, children, className}: {label: React.ReactNode; children: React.ReactNode; className?: string}) { const [open, setOpen] = useState(false); return <span className={cx('v2-popover-wrap', className)}><Button aria-expanded={open} onClick={() => setOpen(!open)}>{label}</Button>{open ? <span role="dialog" className="v2-popover">{children}</span> : null}</span> }

export function Menu({label, items, className}: {label: React.ReactNode; items: Array<{label: React.ReactNode; onSelect?: () => void; disabled?: boolean}>; className?: string}) { const [open, setOpen] = useState(false); return <span className={cx('v2-menu-wrap', className)}><Button aria-haspopup="menu" aria-expanded={open} onClick={() => setOpen(!open)}>{label}</Button>{open ? <div role="menu" className="v2-menu">{items.map((item, i) => <button type="button" role="menuitem" disabled={item.disabled} key={i} onClick={() => { item.onSelect?.(); setOpen(false) }}>{item.label}</button>)}</div> : null}</span> }

export function Tooltip({label, children}: {label: React.ReactNode; children: React.ReactElement}) { const [open, setOpen] = useState(false); return <span className="v2-tooltip-wrap" onMouseEnter={() => setOpen(true)} onMouseLeave={() => setOpen(false)} onFocus={() => setOpen(true)} onBlur={() => setOpen(false)}>{children}{open ? <span role="tooltip" className="v2-tooltip">{label}</span> : null}</span> }
export function HelpPopover({label}: {label: React.ReactNode}) { return <Popover label="?">{label}</Popover> }

export function Select({value, onValueChange, options, placeholder, ariaLabel}: {value?: string; onValueChange?: (value: string) => void; options: Array<{value: string; label: string}>; placeholder?: string; ariaLabel?: string}) { return <select aria-label={ariaLabel} className="v2-input" value={value ?? ''} onChange={e => onValueChange?.(e.target.value)}><option value="" disabled>{placeholder ?? 'Select…'}</option>{options.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}</select> }

export function Combobox({value, onValueChange, options, placeholder, ariaLabel}: {value?: string; onValueChange?: (value: string) => void; options: Array<{value: string; label: string}>; placeholder?: string; ariaLabel?: string}) { const [query, setQuery] = useState(value ?? ''); const [open, setOpen] = useState(false); const filtered = options.filter(o => o.label.toLowerCase().includes(query.toLowerCase())); return <span className="v2-combobox"><Input role="combobox" aria-label={ariaLabel} aria-expanded={open} value={query} placeholder={placeholder} onFocus={() => setOpen(true)} onChange={e => {setQuery(e.target.value); setOpen(true)}} onKeyDown={e => e.key === 'Escape' && setOpen(false)}/>{open ? <div role="listbox" className="v2-menu">{filtered.map(o => <button type="button" role="option" aria-selected={o.value === value} key={o.value} onClick={() => {setQuery(o.label); onValueChange?.(o.value); setOpen(false)}}>{o.label}</button>)}</div> : null}</span> }

export function Tabs({tabs, value, onValueChange}: {tabs: Array<{value: string; label: React.ReactNode; content: React.ReactNode}>; value?: string; onValueChange?: (value: string) => void}) { const selected = value ?? tabs[0]?.value; return <div className="v2-tabs"><div role="tablist">{tabs.map(t => <button type="button" role="tab" aria-selected={t.value === selected} key={t.value} onClick={() => onValueChange?.(t.value)}>{t.label}</button>)}</div><div role="tabpanel">{tabs.find(t => t.value === selected)?.content}</div></div> }

export type Toast = {id: string; message: React.ReactNode; undo?: () => void}
export function ToastTray({toasts, onDismiss}: {toasts: Toast[]; onDismiss?: (id: string) => void}) { return <div aria-live="polite" className="v2-toast-tray">{toasts.map(t => <div role="status" className="v2-toast" key={t.id}><span>{t.message}</span>{t.undo ? <Button onClick={() => {t.undo?.(); onDismiss?.(t.id)}}>Undo</Button> : null}<Button aria-label="Dismiss" onClick={() => onDismiss?.(t.id)}>×</Button></div>)}</div> }
export function Separator({orientation = 'horizontal'}: {orientation?: 'horizontal'|'vertical'}) { return <div role="separator" aria-orientation={orientation} className={cx('v2-separator', `v2-separator-${orientation}`)}/> }

export function ArmedConfirm({children, onConfirm, label = 'Confirm'}: {children: React.ReactNode; onConfirm: () => void; label?: string}) { const [armed, setArmed] = useState(false); return <Button aria-label={armed ? label : undefined} onClick={() => armed ? (onConfirm(), setArmed(false)) : setArmed(true)}>{armed ? label : children}</Button> }
export function UnsavedGuard({dirty, children, message = 'You have unsaved changes.'}: {dirty: boolean; children: React.ReactNode; message?: string}) { useEffect(() => { if (!dirty) return; const fn = (e: BeforeUnloadEvent) => {e.preventDefault(); e.returnValue = message}; window.addEventListener('beforeunload', fn); return () => window.removeEventListener('beforeunload', fn) }, [dirty, message]); return <>{children}</> }
export function DesktopNotice({children = 'This area is available on a larger screen.'}: {children?: React.ReactNode}) { return <div className="v2-desktop-notice" role="note">{children}</div> }
export function Legend({items, max = 6}: {items: Array<{label: string; color?: string}>; max?: number}) { const visible = items.slice(0, max); const extra = Math.max(0, items.length - visible.length); return <div className="v2-legend" data-lg={items.length}>{visible.map((item, i) => <span key={i} className="v2-legend-item"><i aria-hidden="true" className={cx('v2-legend-dot', item.color)}/>{item.label}</span>)}{extra ? <span>+{extra}</span> : null}</div> }
export function Bdi({children, ...props}: React.HTMLAttributes<HTMLElement>) { return <bdi {...props}>{children}</bdi> }
