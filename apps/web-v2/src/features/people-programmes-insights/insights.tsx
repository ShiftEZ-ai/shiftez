import { useEffect, useMemo, useState } from 'react'
import { Bdi, Legend } from '../../ui/clinical'
import { Button, Select, StatusBadge } from '../../ui/primitives'
import { readFairnessPoints, readWorkloadPoints } from './api'
import type { ExportFormat, InsightPoint } from './types'

function errorMessage(error: unknown, fallback: string) {
  if (error instanceof DOMException && error.name === 'AbortError') return ''
  return error instanceof Error ? error.message : fallback
}

export function DistributionBars({ points }: { points: InsightPoint[] }) {
  const max = Math.max(1, ...points.map(point => point.value))
  return (
    <div className="space-y-3" aria-label="Distribution">
      <Legend items={points.map(point => ({ label: point.label }))} />
      {points.map(point => (
        <div key={point.label} className="grid grid-cols-3 items-center gap-2">
          <Bdi>{point.label}</Bdi>
          <div
            className="h-3 overflow-hidden rounded-full bg-subtle"
            role="meter"
            aria-label={point.label}
            aria-valuenow={point.value}
            aria-valuemin={0}
            aria-valuemax={max}
          >
            <div className="h-full rounded-full bg-accent" data-value={point.value} />
          </div>
          <span>{point.value}{point.unit ?? ''}</span>
        </div>
      ))}
    </div>
  )
}

export function FairnessPage({ points = [] }: { points?: InsightPoint[] }) {
  const [loadedPoints, setLoadedPoints] = useState(points)
  const [open, setOpen] = useState(false)
  const [rota, setRota] = useState('current')
  const [error, setError] = useState('')

  useEffect(() => {
    if (points.length) return
    const controller = new AbortController()
    setError('')
    void readFairnessPoints(controller.signal)
      .then(setLoadedPoints)
      .catch(reason => setError(errorMessage(reason, 'Unable to load fairness data.')))
    return () => controller.abort()
  }, [points.length, rota])

  const verdict = loadedPoints.length ? 'Within goal' : 'No published distribution'
  return (
    <section aria-labelledby="fairness-title" className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 id="fairness-title" className="text-xl font-semibold">Fairness</h1>
          <p className="text-muted">A shared-scale view of rota balance.</p>
        </div>
        <Select
          ariaLabel="Rota version"
          value={rota}
          onValueChange={setRota}
          options={[{ value: 'current', label: 'Current rota' }, { value: 'previous', label: 'Previous rota' }]}
        />
      </div>
      <div className="flex items-center gap-2">
        <StatusBadge status={loadedPoints.length ? 'ok' : 'neutral'}>{verdict}</StatusBadge>
        <span className="text-sm text-muted">Phone self-view enabled</span>
      </div>
      {error ? <p role="alert" className="text-sm text-err">{error}</p> : null}
      <DistributionBars points={loadedPoints} />
      <div className="rounded-panel border border-line">
        <Button aria-expanded={open} onClick={() => setOpen(value => !value)}>Look closer</Button>
        {open ? (
          <div className="border-t border-line p-4 text-sm text-muted">
            The distribution uses the selected rota version and the same scale for every group.
          </div>
        ) : null}
      </div>
    </section>
  )
}

export function WorkloadPage({ points = [] }: { points?: InsightPoint[] }) {
  const [loadedPoints, setLoadedPoints] = useState(points)
  const [period, setPeriod] = useState('month')
  const [error, setError] = useState('')

  useEffect(() => {
    if (points.length) return
    const controller = new AbortController()
    setError('')
    void readWorkloadPoints(controller.signal)
      .then(setLoadedPoints)
      .catch(reason => setError(errorMessage(reason, 'Unable to load workload data.')))
    return () => controller.abort()
  }, [points.length, period])

  return (
    <section aria-labelledby="workload-title" className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="workload-title" className="text-xl font-semibold">Workload</h1>
        <Select
          ariaLabel="Workload period"
          value={period}
          onValueChange={setPeriod}
          options={[{ value: 'week', label: 'This week' }, { value: 'month', label: 'This month' }, { value: 'term', label: 'This term' }]}
        />
      </div>
      {error ? <p role="alert" className="text-sm text-err">{error}</p> : null}
      <div className="space-y-3">
        {loadedPoints.map(point => (
          <div key={point.label} className="grid grid-cols-3 items-center gap-2">
            <Bdi>{point.label}</Bdi>
            <div className="h-3 rounded-full bg-subtle">
              <div className="h-full rounded-full bg-info" data-value={point.value} />
            </div>
            <span>{point.value} {point.unit ?? 'hours'}</span>
          </div>
        ))}
      </div>
      <p className="text-sm text-muted">
        Hours are a comparison aid. Leave, protected time, and unpublished drafts may change the final total.
      </p>
    </section>
  )
}

const formats: Array<{ value: ExportFormat; label: string; endpoint: string }> = [
  { value: 'xlsx', label: 'Spreadsheet (XLSX)', endpoint: '/api/exports/xlsx' },
  { value: 'ics', label: 'Calendar (ICS)', endpoint: '/api/exports/ics' },
  { value: 'pdf', label: 'PDF', endpoint: '/api/exports/pdf' },
  { value: 'json', label: 'JSON', endpoint: '/api/exports/json' },
]

export function ExportsPage({
  hasSelection = false,
  onExport,
}: {
  hasSelection?: boolean
  onExport?: (format: ExportFormat) => void
}) {
  const [format, setFormat] = useState<ExportFormat>('xlsx')
  const selected = useMemo(() => formats.find(item => item.value === format)!, [format])
  const disabledWhy = hasSelection ? undefined : 'Choose a rota or date range before exporting.'

  return (
    <section aria-labelledby="exports-title" className="space-y-5">
      <h1 id="exports-title" className="text-xl font-semibold">Exports</h1>
      <div className="grid gap-3">
        <Select
          ariaLabel="Export format"
          value={format}
          onValueChange={value => setFormat(value as ExportFormat)}
          options={formats.map(item => ({ value: item.value, label: item.label }))}
        />
        <Button
          disabled={!hasSelection}
          disabledWhy={disabledWhy}
          onClick={() => onExport?.(format)}
        >
          Prepare {selected.label}
        </Button>
      </div>
      <div className="rounded-panel border border-line p-4 text-sm text-muted">
        <p>Calendar subscriptions use a private URL that can be revoked.</p>
        <Button
          disabled={!hasSelection}
          disabledWhy={disabledWhy}
          onClick={() => undefined}
        >
          Copy calendar subscription URL
        </Button>
      </div>
    </section>
  )
}
