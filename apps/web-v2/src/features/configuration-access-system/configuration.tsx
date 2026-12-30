import { useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { CollectionPage } from '../../ui/shared/CollectionPage'
import { DataTable } from '../../ui/shared/DataTable'
import { DetailsPanel } from '../../ui/shared/RecordDetail'
import { RecordForm, type FieldSchema } from '../../ui/shared/RecordForm'
import { Button, Input, StatusBadge, ToastTray } from '../../ui/primitives'
import { Bdi, UnsavedGuard } from '../../ui/clinical'
import { can, type Session } from '../../core/auth/session'
import { scopedKey } from '../../core/query/client'
import { listRecords, removeRecord, saveRecord, saveSettings, refusalFields, type Row } from './api'
import { COLLECTION_KINDS, type ConfigDescriptor, type ConfigField, type ConfigDescriptor as Descriptor, useConfigDescriptors } from './descriptors'
import { pushToast } from '../../core/ui/toast'

function fieldToSchema(field: ConfigField): FieldSchema { return { name: field.name, label: field.label, required: field.required, type: field.type } }
function SaveBar({ dirty, saving, onSave, onUndo }: { dirty: boolean; saving: boolean; onSave: () => void; onUndo: () => void }) { if (!dirty) return null; return <div className="sticky bottom-2 z-20 mt-4 flex items-center justify-between gap-3 rounded-panel border border-line bg-surface p-3 shadow-lg" role="region" aria-label="Unsaved changes"><span className="text-sm">Unsaved changes</span><div className="flex gap-2"><Button variant="ghost" onClick={onUndo} disabled={saving} disabledWhy="Saving is in progress">Undo</Button><Button variant="primary" onClick={onSave} busy={saving}>Save changes</Button></div></div> }

export function SettingsSection({ descriptor, session }: { descriptor: ConfigDescriptor; session?: Session }) {
  const [values, setValues] = useState<Row>({}); const [saved, setSaved] = useState<Row>({}); const [dirty, setDirty] = useState(false); const [saving, setSaving] = useState(false); const [errors, setErrors] = useState<Record<string, string>>({}); const [notice, setNotice] = useState('')
  const writable = can(session, descriptor.capabilities.write)
  const save = async () => { setSaving(true); setErrors({}); try { const previous = saved; await saveSettings(descriptor.kind, values); setSaved(values); setDirty(false); setNotice('Saved'); pushToast(`${descriptor.label} saved`, () => { setValues(previous); setDirty(true); setNotice('Undo ready to save') }) } catch (error) { const mapped = refusalFields(error); setErrors({ ...mapped.fields, _form: mapped.form ?? 'Request refused' }) } finally { setSaving(false) } }
  const onSubmit = (next: Record<string, string>): Record<string, string> => { setValues(next); setDirty(true); return writable ? {} as Record<string, string> : { _form: 'You do not have permission to change this setting.' } }
  return <UnsavedGuard dirty={dirty}><CollectionPage title={descriptor.label} actions={<StatusBadge status={writable ? 'info' : 'neutral'}>{writable ? 'Editable' : 'Read only'}</StatusBadge>}><div className="max-w-2xl rounded-panel border border-line bg-surface p-4"><RecordForm fields={descriptor.fields.map(fieldToSchema)} onSubmit={onSubmit} /><div aria-live="polite" className="mt-2 text-sm text-err">{errors._form}</div>{Object.entries(errors).filter(([key]) => key !== '_form').map(([key, message]) => <div key={key} className="text-sm text-err">{key}: {message}</div>)}</div><SaveBar dirty={dirty} saving={saving} onSave={() => void save()} onUndo={() => { setValues(saved); setDirty(false); setErrors({}); setNotice('') }} />{notice ? <div role="status" className="mt-2 text-sm text-ok">{notice}</div> : null}</CollectionPage></UnsavedGuard>
}

export function CollectionCatalogue({ descriptor, session }: { descriptor: Descriptor; session?: Session }) {
  const queryClient = useQueryClient(); const [selected, setSelected] = useState<Row | null>(null); const [creating, setCreating] = useState(false); const [search, setSearch] = useState('')
  const queryKey = scopedKey(session?.orgId, session?.deptId, 'configuration', descriptor.kind)
  const query = useQuery({ queryKey, queryFn: () => listRecords(descriptor.kind) })
  const rows = useMemo(() => (query.data ?? []).filter(row => !search || Object.values(row).some(value => String(value).toLowerCase().includes(search.toLowerCase()))), [query.data, search])
  const columns = useMemo(() => [...descriptor.fields.slice(0, 5).map(field => ({ accessorKey: field.name, header: field.label, cell: ({ getValue }: { getValue: () => unknown }) => <Bdi>{String(getValue() ?? '—')}</Bdi> })), { id: 'actions', header: 'Actions', cell: ({ row }: { row: { original: Row } }) => <Button variant="secondary" onClick={() => setSelected(row.original)}>Open</Button> }], [descriptor.fields])
  const writable = can(session, descriptor.capabilities.write)
  const close = () => { setSelected(null); setCreating(false) }
  const save = async (values: Record<string, string>) => { await saveRecord(descriptor.kind, values, selected?.id); await queryClient.invalidateQueries({ queryKey }); close(); pushToast(`${descriptor.singular} saved`) }
  const remove = async () => { if (!selected?.id) return; await removeRecord(descriptor.kind, selected.id); await queryClient.invalidateQueries({ queryKey }); close(); pushToast(`${descriptor.singular} archived`) }
  return <CollectionPage title={descriptor.label} search={<Input value={search} onChange={event => setSearch(event.target.value)} placeholder="Search records" aria-label="Search records" />} actions={<Button onClick={() => setCreating(true)} disabled={!writable} disabledWhy="You do not have permission to create records">New {descriptor.singular}</Button>}>{query.isLoading ? <p role="status">Loading records…</p> : query.error ? <p role="alert" className="text-err">Could not load records.</p> : rows.length ? <DataTable data={rows} columns={columns} getRowId={row => String(row.id ?? row.name ?? '')} /> : <p className="rounded-panel border border-dashed border-line p-8 text-center text-muted">No {descriptor.label.toLowerCase()} found.</p>}<DetailsPanel open={creating || !!selected} title={creating ? `New ${descriptor.singular}` : `${descriptor.label} details`} onClose={close} kind={descriptor.kind}><RecordForm fields={descriptor.fields.map(fieldToSchema)} onSubmit={save} />{selected?.id && writable ? <Button variant="danger" className="mt-4" onClick={() => void remove()}>Archive</Button> : null}</DetailsPanel><ToastTray /></CollectionPage>
}
export function ConfigurationHome({ session }: { session?: Session }) { const descriptors = useConfigDescriptors(session?.orgId, session?.deptId); const [kind, setKind] = useState<(typeof COLLECTION_KINDS)[number]>(COLLECTION_KINDS[0]); const map = descriptors.data ?? {}; const descriptor = map[kind]; return <div className="space-y-4"><div className="flex flex-wrap gap-2" role="tablist" aria-label="Configuration catalogues">{COLLECTION_KINDS.map(item => <Button key={item} variant={item === kind ? 'primary' : 'secondary'} onClick={() => setKind(item)}>{map[item]?.label ?? item}</Button>)}</div>{descriptor ? <CollectionCatalogue descriptor={descriptor} session={session} /> : <p role="status">Loading configuration descriptors…</p>}</div> }
export function descriptorFormFields(descriptor: ConfigDescriptor): FieldSchema[] { return descriptor.fields.map(fieldToSchema) }
