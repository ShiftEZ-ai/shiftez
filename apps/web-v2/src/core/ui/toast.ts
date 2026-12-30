import { useSyncExternalStore } from 'react'
export type Toast = { id: string; message: string; undo?: () => void }
let toasts: Toast[] = []
const listeners = new Set<() => void>()
const emit = () => listeners.forEach(listener => listener())
export function pushToast(message: string, undo?: () => void) { const id = globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random()}`; toasts = [...toasts, { id, message, undo }].slice(-4); emit(); return id }
export function dismissToast(id: string) { toasts = toasts.filter(toast => toast.id !== id); emit() }
export function clearToasts() { toasts = []; emit() }
export function useToasts() { return useSyncExternalStore(listener => { listeners.add(listener); return () => listeners.delete(listener) }, () => toasts, () => []) }
