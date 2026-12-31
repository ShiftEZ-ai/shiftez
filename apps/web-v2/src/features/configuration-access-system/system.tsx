import { useMemo, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import type { ColumnDef } from '@tanstack/react-table';
import { can, type Session } from '../../core/auth/session';
import { scopedKey } from '../../core/query/client';
import { ArmedConfirm, Bdi } from '../../ui/clinical';
import { Button, Input, StatusBadge } from '../../ui/primitives';
import { CollectionPage } from '../../ui/shared/CollectionPage';
import { DataTable } from '../../ui/shared/DataTable';
import { DetailsPanel } from '../../ui/shared/RecordDetail';
import { RecordForm } from '../../ui/shared/RecordForm';
import { command, listRecords, type Row } from './api';

function filterRows(rows: Row[], search: string) {
  const needle = search.trim().toLowerCase();
  return !needle
    ? rows
    : rows.filter((row) =>
        Object.values(row).some((value) =>
          String(value ?? '')
            .toLowerCase()
            .includes(needle),
        ),
      );
}

function SystemTable({
  title,
  endpoint,
  session,
  search = '',
  children,
}: {
  title: string;
  endpoint: string;
  session?: Session;
  search?: string;
  children?: (row: Row) => ReactNode;
}) {
  const query = useQuery({
    queryKey: scopedKey(session?.orgId, session?.deptId, 'system', endpoint),
    queryFn: () => listRecords(endpoint),
  });
  const rows = useMemo(
    () => filterRows(query.data ?? [], search),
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
      cell: ({ row }) => children?.(row.original),
    },
  ];

  if (query.isLoading) return <p role="status">Loading…</p>;
  if (query.error)
    return (
      <p role="alert" className="text-err">
        Could not load {title.toLowerCase()}.
      </p>
    );
  return (
    <DataTable
      data={rows}
      columns={columns}
      getRowId={(row) => String(row.id ?? row.name ?? '')}
    />
  );
}

export function SystemImports({ session }: { session?: Session }) {
  const [preview, setPreview] = useState<Row | null>(null);
  const [search, setSearch] = useState('');
  const writable = can(session, 'bulk.apply');

  return (
    <>
      <CollectionPage
        title="Rota & staff imports"
        search={
          <Input
            aria-label="Search imports"
            placeholder="Search imports"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
          />
        }
      >
        <SystemTable
          title="imports"
          endpoint="imports"
          session={session}
          search={search}
        >
          {(row) => (
            <Button
              disabled={!writable}
              disabledWhy="You do not have permission to apply imports"
              onClick={() => setPreview(row)}
            >
              Review conflicts
            </Button>
          )}
        </SystemTable>
      </CollectionPage>
      <DetailsPanel
        open={!!preview}
        title="Import conflict review"
        onClose={() => setPreview(null)}
      >
        <p className="mb-4 text-sm text-muted">
          Review the server preview before applying changes.
        </p>
        <Button
          disabled={!writable}
          disabledWhy="You do not have permission to apply imports"
          onClick={() => {
            if (preview) {
              void command('/api/commands', {
                kind: 'staff_import.apply',
                payload: { batch_id: preview.id },
              });
            }
            setPreview(null);
          }}
        >
          Apply import
        </Button>
      </DetailsPanel>
    </>
  );
}

export function SystemOperations({ session }: { session?: Session }) {
  const writable =
    can(session, 'system.operations') && can(session, 'integrations.monitor');
  return (
    <CollectionPage title="Operations">
      <SystemTable title="operations" endpoint="operations" session={session}>
        {() => (
          <Button
            disabled={!writable}
            disabledWhy="You do not have permission to refresh operations"
            onClick={() =>
              void command('/api/commands', {
                kind: 'monitor.refresh',
                payload: {},
              })
            }
          >
            Refresh monitor
          </Button>
        )}
      </SystemTable>
    </CollectionPage>
  );
}

export function SystemDelivery({ session }: { session?: Session }) {
  const writable = can(session, 'system.operations');
  return (
    <CollectionPage title="Delivery">
      <SystemTable title="delivery" endpoint="delivery" session={session}>
        {(row) => (
          <ArmedConfirm
            label="Confirm pause or resume"
            onConfirm={() => {
              if (writable) {
                void command('/api/commands', {
                  kind: 'delivery.pause',
                  payload: { id: row.id, paused: !row.paused },
                });
              }
            }}
          >
            Pause / resume
          </ArmedConfirm>
        )}
      </SystemTable>
    </CollectionPage>
  );
}

export function SystemAudit({ session }: { session?: Session }) {
  const [format, setFormat] = useState<'csv' | 'jsonl'>('csv');
  const [search, setSearch] = useState('');
  return (
    <CollectionPage
      title="Audit log"
      search={
        <Input
          aria-label="Search audit log"
          placeholder="Search audit events"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
      }
      actions={
        <>
          <Button
            variant={format === 'csv' ? 'primary' : 'secondary'}
            onClick={() => setFormat('csv')}
          >
            CSV
          </Button>
          <Button
            variant={format === 'jsonl' ? 'primary' : 'secondary'}
            onClick={() => setFormat('jsonl')}
          >
            JSONL
          </Button>
          <Button
            onClick={() => window.location.assign(`/api/audit.${format}`)}
          >
            Export
          </Button>
        </>
      }
    >
      <SystemTable
        title="audit events"
        endpoint="audit"
        session={session}
        search={search}
      />
    </CollectionPage>
  );
}

export function SystemFeedback({ session }: { session?: Session }) {
  const writable = can(session, 'feedback.triage');
  return (
    <CollectionPage title="Developer feedback">
      <SystemTable title="feedback" endpoint="feedback" session={session}>
        {(row) => (
          <Button
            disabled={!writable}
            disabledWhy="You do not have permission to triage feedback"
            onClick={() =>
              void command('/api/commands', {
                kind: 'feedback.update',
                payload: { id: row.id, status: 'triaged' },
              })
            }
          >
            Triage
          </Button>
        )}
      </SystemTable>
    </CollectionPage>
  );
}

export function ConsoleOrganisations({ session }: { session?: Session }) {
  const [selected, setSelected] = useState<Row | null>(null);
  const operator = can(session, 'platform.organisations');
  return (
    <>
      <CollectionPage title="Organisations">
        <SystemTable
          title="organisations"
          endpoint="platform-organisations"
          session={session}
        >
          {(row) => (
            <Button
              disabled={!operator}
              disabledWhy="You do not have platform operator permission"
              onClick={() => setSelected(row)}
            >
              Manage
            </Button>
          )}
        </SystemTable>
      </CollectionPage>
      <DetailsPanel
        open={!!selected}
        title="Organisation management"
        onClose={() => setSelected(null)}
      >
        <RecordForm
          key={selected?.id ?? 'organisation-new'}
          fields={[
            { name: 'name', label: 'Organisation name', required: true },
            { name: 'billing_status', label: 'Billing status' },
          ]}
          onSubmit={async (values) => {
            await command(
              `/api/platform/organisations/${encodeURIComponent(String(selected?.id))}`,
              values,
            );
            setSelected(null);
          }}
        />
      </DetailsPanel>
    </>
  );
}
