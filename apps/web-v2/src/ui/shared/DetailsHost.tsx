import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
export type DetailsRegistration = { kind: string; title: string; render: (id: string) => ReactNode }
type DetailsContextValue = { open: (kind: string, id: string) => void; close: () => void; register: (entry: DetailsRegistration) => () => void }
const DetailsContext = createContext<DetailsContextValue | null>(null)
export function DetailsHost({ children }: { children: ReactNode }) {
  const [registry, setRegistry] = useState<Record<string, DetailsRegistration>>({})
  const [current, setCurrent] = useState<{ kind: string; id: string }>()
  const value = useMemo<DetailsContextValue>(() => ({ open: (kind, id) => setCurrent({ kind, id }), close: () => setCurrent(undefined), register: entry => { setRegistry(items => ({ ...items, [entry.kind]: entry })); return () => setRegistry(items => { const next = { ...items }; if (next[entry.kind] === entry) delete next[entry.kind]; return next }) } }), [])
  const detail = current ? registry[current.kind] : undefined
  return <DetailsContext.Provider value={value}>{children}{detail && current ? <aside className="fixed inset-y-0 right-0 z-40 v2-details-panel overflow-auto border-l border-line bg-surface p-4 shadow-lg" role="dialog" aria-label={detail.title}><div className="flex items-center justify-between"><h2 className="text-lg font-semibold">{detail.title}</h2><button type="button" className="h-11 w-11" aria-label="Close details" onClick={value.close}>×</button></div>{detail.render(current.id)}</aside> : null}</DetailsContext.Provider>
}
export function useDetailsHost() { const context = useContext(DetailsContext); if (!context) throw new Error('useDetailsHost must be used inside DetailsHost'); return context }
export function useDetailsRegistration(entry: DetailsRegistration) { const { register } = useDetailsHost(); useEffect(() => register(entry), [register, entry]) }
