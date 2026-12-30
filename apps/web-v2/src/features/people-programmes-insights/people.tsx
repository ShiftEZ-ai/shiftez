import { useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import { request } from '../../core/api/client'
import { queryClient, scopedKey } from '../../core/query/client'
import { CollectionPage } from '../../ui/shared/CollectionPage'
import { DataTable } from '../../ui/shared/DataTable'
import { DetailsPanel } from '../../ui/shared/RecordDetail'
import { Bdi, Legend } from '../../ui/clinical'
import { Button, Input, StatusBadge, Tabs } from '../../ui/primitives'
import { isStaleRevision, readPeople, readTimeline, updatePerson } from './api'
import type { CapabilitySet, Person, TimelinePerson } from './types'

const areaHues = ['teal', 'sky', 'indigo', 'violet', 'pink', 'amber', 'magenta', 'green'] as const

function hasCapability(capabilities: CapabilitySet, capability: string) {
  return Array.isArray(capabilities)
    ? capabilities.includes(capability)
    : capabilities instanceof Set
      ? capabilities.has(capability)
      : false
}

function isAbortError(error: unknown) {
  return error instanceof DOMException && error.name === 'AbortError'
}

function errorMessage(error: unknown, fallback: string) {
  return isAbortError(error) ? '' : error instanceof Error ? error.message : fallback
}

export function hueForArea(area: string | undefined, areas: readonly string[]) {
  return areaHues[Math.max(0, areas.indexOf(area ?? '')) % areaHues.length] ?? 'slate'
}

export function ContactDirectory({ person }: { person: Person }) {
  const copy = async (value: string) => {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(value)
    }
  }

  return (
    <div className="flex flex-wrap gap-2" aria-label={`${person.display_name} contacts`}>
      <Bdi>{person.display_name}</Bdi>
      {person.phone ? (
        <a className="v2-button" href={`tel:${encodeURIComponent(person.phone)}`}>
          Call <Bdi>{person.phone}</Bdi>
        </a>
      ) : null}
      {person.email ? (
        <a className="v2-button" href={`mailto:${encodeURIComponent(person.email)}`}>
          Email <Bdi>{person.email}</Bdi>
        </a>
      ) : null}
      {person.phone ? <Button onClick={() => void copy(person.phone!)}>Copy phone</Button> : null}
      {person.email ? <Button onClick={() => void copy(person.email!)}>Copy email</Button> : null}
    </div>
  )
}

const personColumns = (open: (person: Person) => void): ColumnDef<Person>[] => [
  {
    accessorKey: 'display_name',
    header: 'Person',
    cell: info => (
      <button
        type="button"
        className="min-h-11 text-left text-accent-text underline"
        onClick={() => open(info.row.original)}
      >
        <Bdi>{info.getValue<string>()}</Bdi>
      </button>
    ),
  },
  {
    accessorKey: 'rank',
    header: 'Rank',
    cell: info => <Bdi>{String(info.getValue() ?? '—')}</Bdi>,
  },
  {
    accessorKey: 'area',
    header: 'Area',
    cell: info => <Bdi>{String(info.getValue() ?? '—')}</Bdi>,
  },
  {
    accessorKey: 'status',
    header: 'Status',
    cell: info => (
      <StatusBadge status={info.getValue() === 'active' ? 'ok' : 'neutral'}>
        {String(info.getValue() ?? 'Unknown')}
      </StatusBadge>
    ),
  },
]

function PersonEditor({ person, onUpdated }: { person: Person; onUpdated?: (person: Person) => void }) {
  const [draft, setDraft] = useState({
    display_name: person.display_name,
    rank: person.rank ?? '',
    area: person.area ?? '',
    email: person.email ?? '',
    phone: person.phone ?? '',
  })
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  useEffect(() => {
    setDraft({
      display_name: person.display_name,
      rank: person.rank ?? '',
      area: person.area ?? '',
      email: person.email ?? '',
      phone: person.phone ?? '',
    })
    setMessage('')
  }, [person])

  const dirty =
    draft.display_name !== person.display_name ||
    draft.rank !== (person.rank ?? '') ||
    draft.area !== (person.area ?? '') ||
    draft.email !== (person.email ?? '') ||
    draft.phone !== (person.phone ?? '')

  const save = async () => {
    setBusy(true)
    setMessage('')
    try {
      await updatePerson(person.id, draft)
      onUpdated?.({ ...person, ...draft })
      setMessage('Person saved')
    } catch (error) {
      setMessage(
        isStaleRevision(error)
          ? 'This person changed on the server. Reload before saving.'
          : error instanceof Error
            ? error.message
            : 'Save refused',
      )
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="mt-4 space-y-3" aria-label="Edit person">
      <label className="block">
        Name
        <Input
          aria-label="Person name"
          value={draft.display_name}
          onChange={event => setDraft(current => ({ ...current, display_name: event.target.value }))}
        />
      </label>
      <label className="block">
        Rank
        <Input
          aria-label="Person rank"
          value={draft.rank}
          onChange={event => setDraft(current => ({ ...current, rank: event.target.value }))}
        />
      </label>
      <label className="block">
        Area
        <Input
          aria-label="Person area"
          value={draft.area}
          onChange={event => setDraft(current => ({ ...current, area: event.target.value }))}
        />
      </label>
      <label className="block">
        Email
        <Input
          aria-label="Person email"
          type="email"
          value={draft.email}
          onChange={event => setDraft(current => ({ ...current, email: event.target.value }))}
        />
      </label>
      <label className="block">
        Phone
        <Input
          aria-label="Person phone"
          value={draft.phone}
          onChange={event => setDraft(current => ({ ...current, phone: event.target.value }))}
        />
      </label>
      <Button
        busy={busy}
        disabled={!dirty}
        disabledWhy="There are no changes to save."
        onClick={() => void save()}
      >
        Save person
      </Button>
      {message ? <p role="status" className="text-sm text-muted">{message}</p> : null}
    </div>
  )
}

type SessionCapabilities = { permissions?: string[]; capabilities?: string[] }

export function PersonHub({
  person,
  open,
  onClose,
  capabilities,
  onUpdated,
}: {
  person: Person | null
  open: boolean
  onClose: () => void
  capabilities?: CapabilitySet
  onUpdated?: (person: Person) => void
}) {
  const session = useQuery<SessionCapabilities>({
    queryKey: scopedKey('session', 'session', 'me'),
    queryFn: () => request<SessionCapabilities>('/api/me'),
    enabled: !capabilities,
    staleTime: 60_000,
  }, queryClient)
  const effectiveCapabilities: CapabilitySet =
    capabilities ?? session.data?.capabilities ?? session.data?.permissions ?? []
  const tabs = [
    { value: 'overview', label: 'Overview', allowed: true },
    { value: 'schedule', label: 'Schedule', allowed: hasCapability(effectiveCapabilities, 'schedule.read_team') },
    { value: 'workload', label: 'Workload', allowed: hasCapability(effectiveCapabilities, 'fairness.read_team') },
    { value: 'requests', label: 'Requests', allowed: hasCapability(effectiveCapabilities, 'request.decide') },
    { value: 'rules', label: 'Rules', allowed: hasCapability(effectiveCapabilities, 'rules.read') },
    { value: 'quotas', label: 'Quotas', allowed: hasCapability(effectiveCapabilities, 'planning.read') },
    { value: 'history', label: 'History', allowed: hasCapability(effectiveCapabilities, 'audit.read') },
    { value: 'access', label: 'Access', allowed: hasCapability(effectiveCapabilities, 'access.system_roles') },
  ]
    .filter(tab => tab.allowed)
    .map(({ value, label }) => ({
      value,
      label,
      content: (
        <div className="mt-4 space-y-3">
          <h3 className="font-semibold">{label}</h3>
          {value === 'overview' && person ? (
            <>
              <PersonEditor person={person} onUpdated={onUpdated} />
              <ContactDirectory person={person} />
            </>
          ) : (
            <p className="text-muted">
              {label} for <Bdi>{person?.display_name}</Bdi> is loaded from the person record.
            </p>
          )}
        </div>
      ),
    }))

  return (
    <DetailsPanel
      open={open && Boolean(person)}
      title={person?.display_name ?? 'Person'}
      onClose={onClose}
      kind="person"
    >
      <div className="mt-4">{person ? <Tabs tabs={tabs} /> : null}</div>
    </DetailsPanel>
  )
}

export function WhereIsEveryone({ people: initial = [] }: { people?: TimelinePerson[] }) {
  const [people, setPeople] = useState(initial)
  const [selected, setSelected] = useState<string | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    if (initial.length) return
    const controller = new AbortController()
    void readTimeline(controller.signal)
      .then(setPeople)
      .catch(reason => setError(errorMessage(reason, 'Unable to load the timeline.')))
    return () => controller.abort()
  }, [initial.length])

  const areas = useMemo(
    () => [...new Set(people.flatMap(person => person.segments?.map(segment => segment.area).filter(Boolean) ?? []))] as string[],
    [people],
  )

  return (
    <section aria-labelledby="where-everyone-title" className="mt-8 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="where-everyone-title" className="text-lg font-semibold">Where is everyone</h2>
        <Legend items={areas.map(area => ({ label: area, color: `duty-${hueForArea(area, areas)}` }))} />
      </div>
      <div className="overflow-auto rounded-panel border border-line">
        <table className="w-full border-collapse text-left text-sm">
          <thead>
            <tr>
              <th className="border-b border-line px-3 py-2">Person</th>
              <th className="border-b border-line px-3 py-2">Today</th>
              <th className="border-b border-line px-3 py-2">Assign</th>
            </tr>
          </thead>
          <tbody>
            {people.map(person => (
              <tr key={person.id} className="focus-within:bg-subtle hover:bg-subtle">
                <td className="border-b border-line px-3 py-3"><Bdi>{person.display_name}</Bdi></td>
                <td className="border-b border-line px-3 py-3">
                  <div className="flex min-w-80 gap-1">
                    {(person.segments ?? []).map(segment => (
                      <button
                        key={segment.id}
                        type="button"
                        className="min-h-11 flex-1 rounded-control border border-line bg-subtle px-2 text-left"
                        data-hue={hueForArea(segment.area, areas)}
                        aria-label={`${segment.label} for ${person.display_name}`}
                        onClick={() => setSelected(segment.id)}
                      >
                        {segment.label}
                      </button>
                    ))}
                  </div>
                </td>
                <td className="border-b border-line px-3 py-3">
                  <Button onClick={() => setSelected(person.id)} aria-label={`Assign rotation to ${person.display_name}`}>
                    Assign
                  </Button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {error ? <p role="alert" className="text-sm text-err">{error}</p> : null}
      {selected ? (
        <div role="status" className="text-sm text-muted">
          Selection ready for rotation assignment. <Button onClick={() => setSelected(null)}>Done</Button>
        </div>
      ) : null}
    </section>
  )
}

export function PeoplePage({ people: initial = [], capabilities }: { people?: Person[]; capabilities?: CapabilitySet }) {
  const [people, setPeople] = useState(initial)
  const [query, setQuery] = useState('')
  const [openPerson, setOpenPerson] = useState<Person | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    if (initial.length) return
    const controller = new AbortController()
    void readPeople(controller.signal)
      .then(setPeople)
      .catch(reason => setError(errorMessage(reason, 'Unable to load people.')))
    return () => controller.abort()
  }, [initial.length])

  const filtered = people.filter(person =>
    `${person.display_name} ${person.rank ?? ''} ${person.area ?? ''}`.toLowerCase().includes(query.toLowerCase()),
  )

  return (
    <>
      <CollectionPage
        title="People"
        search={
          <Input
            aria-label="Search people"
            placeholder="Search people"
            value={query}
            onChange={event => setQuery(event.target.value)}
          />
        }
        actions={<a className="v2-button" href="#/bulk">Bulk actions</a>}
      >
        <DataTable data={filtered} columns={personColumns(setOpenPerson)} getRowId={person => person.id} />
      </CollectionPage>
      {error ? <p role="alert" className="text-sm text-err">{error}</p> : null}
      <WhereIsEveryone people={people} />
      <PersonHub
        person={openPerson}
        open={Boolean(openPerson)}
        onClose={() => setOpenPerson(null)}
        capabilities={capabilities}
        onUpdated={updated => {
          setPeople(current => current.map(item => item.id === updated.id ? updated : item))
          setOpenPerson(updated)
        }}
      />
    </>
  )
}
