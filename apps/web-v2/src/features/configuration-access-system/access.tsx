import { useMemo, useState, type ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import type { ColumnDef } from '@tanstack/react-table';
import { can, type Session } from '../../core/auth/session';
import { scopedKey } from '../../core/query/client';
import { ArmedConfirm, Bdi } from '../../ui/clinical';
import { Button, Input, StatusBadge } from '../../ui/primitives';
import { CollectionPage } from '../../ui/shared/CollectionPage';
import { DataTable } from '../../ui/shared/DataTable';
import { command, listRecords, type Row } from './api';

const accessQuery = (session: Session | undefined, key: string) =>
  scopedKey(session?.orgId, session?.deptId, 'access', key);

function matchesSearch(row: Row, search: string) {
  const needle = search.trim().toLowerCase();
  return (
    !needle ||
    Object.values(row).some((value) =>
      String(value ?? '')
        .toLowerCase()
        .includes(needle),
    )
  );
}

function AccessTable({
  title,
  endpoint,
  session,
  actions,
}: {
  title: string;
  endpoint: string;
  session?: Session;
  actions?: (row: Row) => ReactNode;
}) {
  const [search, setSearch] = useState('');
  const query = useQuery({
    queryKey: accessQuery(session, endpoint),
    queryFn: () => listRecords(endpoint),
  });
  const rows = useMemo(
    () => (query.data ?? []).filter((row) => matchesSearch(row, search)),
    [query.data, search],
  );
  const columns: ColumnDef<Row>[] = [
    {
      accessorKey: 'name',
      header: 'Name',
      cell: ({ getValue }) => <Bdi>{String(getValue() ?? '—')}</Bdi>,
    },
    {
      accessorKey: 'status',
      header: 'Status',
      cell: ({ getValue }) => (
        <StatusBadge status="neutral">{String(getValue() ?? '—')}</StatusBadge>
      ),
    },
    {
      id: 'actions',
      header: 'Actions',
      cell: ({ row }) => actions?.(row.original),
    },
  ];

  return (
    <CollectionPage
      title={title}
      search={
        <Input
          aria-label={`Search ${title}`}
          placeholder="Search"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
      }
    >
      {query.isLoading ? <p role="status">Loading…</p> : null}
      {query.error ? (
        <p role="alert" className="text-err">
          Could not load {title.toLowerCase()}.
        </p>
      ) : null}
      {!query.isLoading && !query.error ? (
        <DataTable
          data={rows}
          columns={columns}
          getRowId={(row) => String(row.id ?? row.name ?? '')}
        />
      ) : null}
    </CollectionPage>
  );
}

export function AccessPeople({ session }: { session?: Session }) {
  return (
    <AccessTable
      title="People & roles"
      endpoint="people"
      session={session}
      actions={(row) => (
        <Button
          disabled={!can(session, 'role.grant')}
          disabledWhy="You do not have permission to grant roles"
          onClick={() =>
            void command('/api/commands', {
              kind: 'account.invite',
              payload: { id: row.id },
            })
          }
        >
          Invite / link
        </Button>
      )}
    />
  );
}

export function AccessRoutes({ session }: { session?: Session }) {
  return (
    <AccessTable
      title="Review routes"
      endpoint="review-routes"
      session={session}
      actions={(row) => (
        <Button
          disabled={!can(session, 'access.system_roles')}
          disabledWhy="You do not have permission to change review routes"
          onClick={() =>
            void command('/api/commands', {
              kind: 'review_route.activate',
              payload: { id: row.id },
            })
          }
        >
          Activate
        </Button>
      )}
    />
  );
}

export function AccessHistory({ session }: { session?: Session }) {
  return (
    <AccessTable
      title="Role history"
      endpoint="role-history"
      session={session}
    />
  );
}

export function AccessSupport({ session }: { session?: Session }) {
  const queryClient = useQueryClient();
  return (
    <AccessTable
      title="Support access"
      endpoint="support-access"
      session={session}
      actions={(row) => (
        <ArmedConfirm
          label="Revoke support access"
          onConfirm={() => {
            void command(
              `/api/support-access/${encodeURIComponent(String(row.id))}/end`,
              {
                reason: 'Ended by operator',
              },
            ).then(() =>
              queryClient.invalidateQueries({
                queryKey: accessQuery(session, 'support-access'),
              }),
            );
          }}
        >
          Revoke
        </ArmedConfirm>
      )}
    />
  );
}
