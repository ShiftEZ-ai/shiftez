import { Button } from './Button'
import { dismissToast, useToasts } from '../../core/ui/toast'
export function ToastTray() { const toasts = useToasts(); return <div aria-live="polite" className="v2-toast-tray">{toasts.map(toast => <div role="status" className="v2-toast" key={toast.id}><span>{toast.message}</span>{toast.undo ? <Button onClick={() => { toast.undo?.(); dismissToast(toast.id) }}>Undo</Button> : null}<Button aria-label="Dismiss" onClick={() => dismissToast(toast.id)}>×</Button></div>)}</div> }
