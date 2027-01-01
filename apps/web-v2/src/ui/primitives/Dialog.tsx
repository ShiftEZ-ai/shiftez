import React, { useEffect, useRef } from 'react'
import { cx } from './utils'

export function Dialog({ open, onOpenChange, title, children, className, initialFocus }: { initialFocus?: string; open: boolean; onOpenChange?: (open: boolean) => void; title?: React.ReactNode; children: React.ReactNode; className?: string }) {
  const dialog = useRef<HTMLElement>(null)
  const returnFocus = useRef<HTMLElement | null>(null)
  useEffect(() => {
    if (!open) return
    returnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const preferred = initialFocus ? dialog.current?.querySelector<HTMLElement>(initialFocus) : null
    const first = dialog.current?.querySelector<HTMLElement>('button,[href],input,select,textarea,[tabindex]:not([tabindex="-1"])')
    if (preferred) preferred.focus()
    else first?.focus()
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.preventDefault(); onOpenChange?.(false); return }
      if (event.key !== 'Tab' || !dialog.current) return
      const focusable = [...dialog.current.querySelectorAll<HTMLElement>('button,[href],input,select,textarea,[tabindex]:not([tabindex="-1"])')].filter(element => !element.hasAttribute('disabled'))
      if (!focusable.length) return
      const index = focusable.indexOf(document.activeElement as HTMLElement)
      const next = event.shiftKey ? (index <= 0 ? focusable.length - 1 : index - 1) : (index === focusable.length - 1 ? 0 : index + 1)
      event.preventDefault(); focusable[next]?.focus()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => { document.removeEventListener('keydown', onKeyDown); returnFocus.current?.focus() }
  }, [open, onOpenChange, initialFocus])
  if (!open) return null
  return <div className="v2-dialog-backdrop" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget) onOpenChange?.(false) }}><section ref={dialog} role="dialog" aria-modal="true" aria-labelledby={title ? 'v2-dialog-title' : undefined} className={cx('v2-dialog', className)}>{title ? <h2 id="v2-dialog-title">{title}</h2> : null}{children}</section></div>
}
