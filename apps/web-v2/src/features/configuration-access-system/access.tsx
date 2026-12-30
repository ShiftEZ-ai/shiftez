import { useQuery, useQueryClient } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { DataTable } from '../../ui/shared/DataTable'
import { CollectionPage } from '../../ui/shared/CollectionPage'
import { Button, Input, StatusBadge } from '../../ui/primitives'
import { ArmedConfirm, Bdi } from '../../ui/clinical'
import { can, type Session } from '../../core/auth/session'
import { scopedKey } from '../../core/query/client'
import { command, listRecords, type Row } from './api'
import type { ColumnDef } from '@tanstack/react-table'

const accessQuery = (session: Session | undefined, key: string) => scopedKey(session?.orgId, session?.deptId, 'access', key)
function AccessTable({ title, endpoint, session, actions }: { title: string; endpoint: string; session?: Session; actions?: (row: Row) => ReactNode }) {
  const query = useQuery({ queryKey: accessQuery(session, endpoint), queryFn: () => listRecords(endpoint) })
  const columns: ColumnDef<Row>[] = [{ accessorKey: 'name', header: 'Name', cell: ({ getValue }) => <Bdi>{String(getValue() ?? '—')}</Bdi> }, { accessorKey: 'status', header: 'Status', cell: ({ getValue }) => <StatusBadge status="neutral">{String(getValue() ?? '—')}</StatusBadge> }, { id: 'actions', header: 'Actions', cell: ({ row }) => actions?.(row.original) }]
  return <CollectionPage title={title} search={<Input aria-label={`Search ${title}`} placeholder="Search" />}>{query.isLoading ? <p role="status">Loading…</p> : query.error ? <p role="alert" className="text-err">Could not load {title.toLowerCase()}.</p> : <DataTable data={query.data ?? []} columns={columns} getRowId={row => String(row.id ?? row.name ?? '')} />}</CollectionPage>
}
export function AccessPeople({ session }: { session?: Session }) { return <AccessTable title="People & roles" endpoint="people" session={session} actions={row => <Button disabled={!can(session, 'access:people:write')} disabledWhy="You do not have permission to invite people" onClick={() => void command('/api/commands', { kind: 'account.invite', payload: { id: row.id } })}>Invite / link</Button>} /> }
export function AccessRoutes({ session }: { session?: Session }) { return <AccessTable title="Review routes" endpoint="review-routes" session={session} actions={row => <Button disabled={!can(session, 'access:routes:write')} disabledWhy="You do not have permission to change review routes" onClick={() => void command('/api/commands', { kind: 'review_route.activate', payload: { id: row.id } })}>Activate</Button>} /> }
export function AccessHistory({ session }: { session?: Session }) { return <AccessTable title="Role history" endpoint="role-history" session={session} /> }
export function AccessSupport({ session }: { session?: Session }) { const queryClient = useQueryClient(); return <AccessTable title="Support access" endpoint="support-access" session={session} actions={row => <ArmedConfirm label="Revoke support access" onConfirm={() => { void command(`/api/support-access/${encodeURIComponent(String(row.id))}/end`, { reason: 'Ended by operator' }).then(() => queryClient.invalidateQueries({ queryKey: accessQuery(session, 'support-access') })) }}>Revoke</ArmedConfirm>} /> }
