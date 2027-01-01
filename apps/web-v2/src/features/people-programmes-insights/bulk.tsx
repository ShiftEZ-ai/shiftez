import { useEffect, useMemo, useRef, useState } from 'react'
import { DesktopNotice } from '../../ui/clinical'
import { Button, Input, Select, StatusBadge } from '../../ui/primitives'
import { ExcelImport } from '../../ui/shared/ExcelImport'
import { applyBulk, isStaleRevision, previewBulk, readSheetRows } from './api'
import type { BulkPreview, BulkSelection, SheetColumn, SheetRow } from './types'

function errorMessage(error: unknown, fallback: string) {
  if (error instanceof DOMException && error.name === 'AbortError') return ''
  return error instanceof Error ? error.message : fallback
}

const defaultSelection: BulkSelection = { collection: 'people', ids: [] }

export function BulkChange({ selection: initialSelection = defaultSelection }: { selection?: BulkSelection }) {
  const [selection, setSelection] = useState(initialSelection)
  const [field, setField] = useState('status')
  const [value, setValue] = useState('active')
  const [preview, setPreview] = useState<BulkPreview | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const changes = useMemo(() => ({ [field]: value }), [field, value])

  const runPreview = async () => {
    setBusy(true)
    setMessage('')
    setError('')
    try {
      setPreview(await previewBulk(selection, changes))
    } catch (reason) {
      setError(errorMessage(reason, 'Preview refused'))
    } finally {
      setBusy(false)
    }
  }

  const apply = async () => {
    if (!preview || preview.refusal) return
    setBusy(true)
    setError('')
    try {
      const result = await applyBulk({ selection, changes, fingerprint: preview.fingerprint })
      setMessage(result.message || 'Changes applied. Undo is available from the command history.')
      setPreview(null)
    } catch (reason) {
      setError(
        isStaleRevision(reason)
          ? 'The selection changed. Preview again before applying.'
          : errorMessage(reason, 'Apply refused'),
      )
    } finally {
      setBusy(false)
    }
  }

  return (
    <section aria-labelledby="bulk-title" className="space-y-5">
      <DesktopNotice>Bulk changes and the sheet editor are available on a larger screen.</DesktopNotice>
      <h1 id="bulk-title" className="text-xl font-semibold">Bulk change</h1>
      <ol className="flex flex-wrap gap-3 text-sm" aria-label="Bulk change steps">
        <li><StatusBadge status="ok">1</StatusBadge> Selection</li>
        <li><StatusBadge status={preview ? 'ok' : 'neutral'}>2</StatusBadge> Server preview</li>
        <li><StatusBadge status="neutral">3</StatusBadge> Apply with Undo</li>
      </ol>
      <div className="grid gap-4 rounded-panel border border-line p-4">
        <label>
          Collection
          <Select
            ariaLabel="Collection"
            value={selection.collection}
            onValueChange={collection => setSelection(current => ({ ...current, collection }))}
            options={[
              { value: 'people', label: 'People' },
              { value: 'rotations', label: 'Rotations' },
              { value: 'memberships', label: 'Memberships' },
            ]}
          />
        </label>
        <label>
          Field
          <Input aria-label="Field" value={field} onChange={event => setField(event.target.value)} />
        </label>
        <label>
          New value
          <Input aria-label="New value" value={value} onChange={event => setValue(event.target.value)} />
        </label>
        <Button
          disabled={!selection.ids.length}
          disabledWhy="Select at least one row before previewing changes."
          busy={busy}
          onClick={() => void runPreview()}
        >
          Preview changes
        </Button>
      </div>
      {error ? <p role="alert" className="text-sm text-err">{error}</p> : null}
      {preview ? (
        <div className="rounded-panel border border-line p-4" aria-live="polite">
          <h2 className="font-semibold">Server preview</h2>
          {preview.refusal ? (
            <p className="mt-2 text-err">{preview.refusal}</p>
          ) : (
            <>
              <p className="mt-2">{preview.affected} rows will change.</p>
              <ul className="mt-2 list-disc pl-5">
                {preview.changes.map(change => (
                  <li key={change.field}>
                    <code>{change.field}</code> from {change.before} to {change.after}
                  </li>
                ))}
              </ul>
              <Button busy={busy} onClick={() => void apply()}>Apply and keep Undo</Button>
            </>
          )}
        </div>
      ) : null}
      {message ? <p role="status" className="text-sm text-muted">{message}</p> : null}
    </section>
  )
}

export function SheetEditor({
  selection = defaultSelection,
  columns = [
    { key: 'display_name', label: 'Name', editable: false },
    { key: 'status', label: 'Status', editable: true },
  ],
  rows: initialRows,
}: {
  selection?: BulkSelection
  columns?: SheetColumn[]
  rows?: SheetRow[]
}) {
  const [rows, setRows] = useState<SheetRow[]>(initialRows ?? [])
  const [dirty, setDirty] = useState<Record<string, unknown>>({})
  const [error, setError] = useState('')
  const firstCell = useRef<HTMLTableCellElement>(null)

  useEffect(() => {
    if (initialRows) return
    const controller = new AbortController()
    void readSheetRows(selection, 0, 500, controller.signal)
      .then(setRows)
      .catch(reason => setError(errorMessage(reason, 'Unable to load sheet rows.')))
    return () => controller.abort()
  }, [initialRows, selection])

  const setCell = (rowId: string, key: string, value: string) => {
    setRows(current => current.map(row => row.id === rowId ? { ...row, [key]: value } : row))
    setDirty(current => ({ ...current, [`${rowId}:${key}`]: value }))
  }

  const save = async () => {
    setError('')
    try {
      for (const [compound, value] of Object.entries(dirty)) {
        const [rowId, key] = compound.split(':')
        await applyBulk({
          selection: { collection: selection.collection, ids: [rowId] },
          changes: { [key]: value },
          fingerprint: String(rows.find(row => row.id === rowId)?.revision ?? ''),
        })
      }
      setDirty({})
    } catch (reason) {
      setError(
        isStaleRevision(reason)
          ? 'A row changed on the server. Reload before saving this cell.'
          : errorMessage(reason, 'Save refused'),
      )
    }
  }

  const fillDown = () => {
    const first = Object.entries(dirty)[0]
    if (!first) return
    const [, value] = first
    const [, key] = first[0].split(':')
    setRows(current => current.map(row => ({ ...row, [key]: value })))
    setDirty(Object.fromEntries(rows.map(row => [`${row.id}:${key}`, value])))
  }

  return (
    <section aria-labelledby="sheet-title" className="mt-8 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 id="sheet-title" className="text-lg font-semibold">Sheet editor</h2>
          <p className="text-sm text-muted">
            Arrow, Tab, and Enter move through editable cells. Fill-down keeps one value across the selected rows.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <ExcelImport area="bulk" dirty={!!Object.keys(dirty).length} />
          <Button
            disabled={!Object.keys(dirty).length}
            disabledWhy="Change a cell before filling down."
            onClick={fillDown}
          >
            Fill down
          </Button>
          <Button
            disabled={!Object.keys(dirty).length}
            disabledWhy="There are no changed cells to save."
            onClick={() => void save()}
          >
            Save changes
          </Button>
        </div>
      </div>
      <div className="overflow-auto rounded-panel border border-line">
        <table className="w-full border-collapse text-left text-sm">
          <thead>
            <tr>
              {columns.map(column => (
                <th key={column.key} className="border-b border-line px-3 py-2">
                  <span>{column.label}</span>
                  <span className="v2-sr-only"> value bar</span>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, rowIndex) => (
              <tr key={row.id}>
                {columns.map((column, columnIndex) => {
                  const editable = column.editable !== false
                  return (
                    <td
                      key={column.key}
                      ref={rowIndex === 0 && columnIndex === 0 ? firstCell : undefined}
                      tabIndex={editable ? 0 : -1}
                      className="border-b border-line px-3 py-2"
                      onKeyDown={event => {
                        if (!editable) return
                        if (event.key === 'ArrowDown' || event.key === 'Enter') {
                          event.preventDefault()
                          ;(event.currentTarget.parentElement?.nextElementSibling?.children[columnIndex] as HTMLElement | undefined)?.focus()
                        }
                        if (event.key === 'ArrowUp') {
                          event.preventDefault()
                          ;(event.currentTarget.parentElement?.previousElementSibling?.children[columnIndex] as HTMLElement | undefined)?.focus()
                        }
                        if (event.key === 'Tab') {
                          event.preventDefault()
                          ;(event.currentTarget.parentElement?.children[columnIndex + (event.shiftKey ? -1 : 1)] as HTMLElement | undefined)?.focus()
                        }
                      }}
                    >
                      {editable ? (
                        <Input
                          aria-label={`${column.label} for ${String(row.display_name ?? row.id)}`}
                          value={String(row[column.key] ?? '')}
                          onChange={event => setCell(row.id, column.key, event.target.value)}
                        />
                      ) : (
                        <span>{String(row[column.key] ?? '')}</span>
                      )}
                    </td>
                  )
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {error ? <p role="alert" className="text-sm text-err">{error}</p> : null}
    </section>
  )
}

export function BulkPage() {
  return (
    <>
      <BulkChange />
      <SheetEditor />
    </>
  )
}
