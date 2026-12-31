import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'
import { UnsavedGuard } from '../primitives'
export function RecordDetail({ title, children }: { title: string; children?: ReactNode }) { return <article><h1 className="text-xl font-semibold">{title}</h1><div className="mt-4">{children}</div></article> }
type DetailsPanelProps = { open: boolean; title: string; onClose: () => void; children?: ReactNode; kind?: string; dirty?: boolean; onBack?: () => void; backLabel?: string; onPrevious?: () => void; onNext?: () => void }
export function DetailsPanel({ open, title, onClose, children, kind = 'default', dirty = false, onBack, backLabel = 'Back', onPrevious, onNext }: DetailsPanelProps) {
  const [width, setWidth] = useState(() => { try { const saved = sessionStorage.getItem(`shiftez:details-width:${kind}`); return saved ? Number(saved) : 420 } catch { return 420 } })
  const resizing = useRef(false)
  const panel = useRef<HTMLElement>(null)
  const returnFocus = useRef<HTMLElement | null>(null)
  useEffect(() => {
    if (!open) return
    returnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const focusable = () => [...(panel.current?.querySelectorAll<HTMLElement>('button,[href],input,select,textarea,[tabindex]:not([tabindex="-1"])') ?? [])]
      .filter(element => !element.hasAttribute('disabled'))
    focusable()[0]?.focus()
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        onClose()
        return
      }
      if (event.key !== 'Tab' || !panel.current) return
      const elements = focusable()
      if (!elements.length) return
      const index = elements.indexOf(document.activeElement as HTMLElement)
      const next = event.shiftKey
        ? (index <= 0 ? elements.length - 1 : index - 1)
        : (index === elements.length - 1 ? 0 : index + 1)
      event.preventDefault()
      elements[next]?.focus()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      returnFocus.current?.focus()
    }
  }, [onClose, open])
  useEffect(() => { if (!open) return; const move = (event: PointerEvent) => { if (!resizing.current) return; const next = Math.min(Math.max(window.innerWidth - event.clientX, 360), window.innerWidth * 0.6); setWidth(next); try { sessionStorage.setItem(`shiftez:details-width:${kind}`, String(Math.round(next))) } catch {} }; const up = () => { resizing.current = false }; window.addEventListener('pointermove', move); window.addEventListener('pointerup', up); return () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up) } }, [kind, open])
  const resizeKey = (event: KeyboardEvent<HTMLDivElement>) => { if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return; event.preventDefault(); const delta = event.key === 'ArrowLeft' ? 24 : -24; const next = Math.min(Math.max(width + delta, 360), window.innerWidth * 0.6); setWidth(next); try { sessionStorage.setItem(`shiftez:details-width:${kind}`, String(Math.round(next))) } catch {} }
  if (!open) return null
  return <UnsavedGuard dirty={dirty}><aside ref={panel} className="w-96 fixed inset-y-0 right-0 z-40 v2-details-panel overflow-auto border-l border-line bg-surface p-4 shadow-lg" role="dialog" aria-modal="true" aria-label={title} data-kind={kind}><div className="flex items-center justify-between"><button className="h-11 px-2 text-accent" onClick={onBack ?? onClose}>‹ {backLabel}</button><div role="separator" aria-orientation="vertical" tabIndex={0} aria-label="Resize details panel" className="h-8 w-3 cursor-col-resize" onPointerDown={() => { resizing.current = true }} onKeyDown={resizeKey} /><button className="h-11 px-2" onClick={onClose} aria-label="Close details">×</button></div><div className="flex items-center justify-between"><h2 className="mt-4 text-lg font-semibold">{title}</h2><div className="flex"><button className="h-11 w-11" aria-label="Previous record" onClick={onPrevious} disabled={!onPrevious}>↑</button><button className="h-11 w-11" aria-label="Next record" onClick={onNext} disabled={!onNext}>↓</button></div></div>{children}</aside></UnsavedGuard>
}
