import React from 'react'
import { Button } from './Button'
export type Toast = { id: string; message: React.ReactNode; undo?: () => void }
export function ToastTray({ toasts, onDismiss }: { toasts: Toast[]; onDismiss?: (id: string) => void }) { return <div aria-live="polite" className="v2-toast-tray">{toasts.map(toast => <div role="status" className="v2-toast" key={toast.id}><span>{toast.message}</span>{toast.undo ? <Button onClick={() => { toast.undo?.(); onDismiss?.(toast.id) }}>Undo</Button> : null}<Button aria-label="Dismiss" onClick={() => onDismiss?.(toast.id)}>×</Button></div>)}</div> }
