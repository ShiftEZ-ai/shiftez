import { useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react';
import { useQuery } from '@tanstack/react-query';
import type { ColumnDef } from '@tanstack/react-table';
import type { AuditCursor, AuditPage, AuditRow } from '../../contracts/types';
import { downloadAudit, type AuditFormat } from '../../core/api/auditDownload';
import { ApiError, bindSessionRead } from '../../core/api/client';
import { useSession, type Session } from '../../core/auth/session';
import { formatDateTime } from '../../core/i18n';
import { scopedKey } from '../../core/query/client';
import { resolveRoute } from '../../routes/manifest';
import { Bdi, Button, Input, StatusBadge } from '../../ui/primitives';
import { CollectionPage } from '../../ui/shared/CollectionPage';
import { DataTable } from '../../ui/shared/DataTable';
import { DetailsPanel } from '../../ui/shared/RecordDetail';

const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
const outcomes = {
  success: ['ok', 'Success'], denied: ['warn', 'Denied'], failure: ['err', 'Failure'],
} as const;

function Outcome({ value }: { value: AuditRow['outcome'] }) {
  const [status, label] = value ? outcomes[value] : ['neutral', 'Not recorded'] as const;
  return <StatusBadge status={status}>{label}</StatusBadge>;
}

function AuditDetails({ event }: { event: AuditRow }) {
  const changes = event.detail?.changes;
  const fields = [
    ['Action', event.action], ['Target type', event.target_type],
    ['Target', event.target_label], ['Target ID', event.target_id],
    ['Reason', event.reason], ['Reference', event.correlation_id],
    ['Event ID', event.id], ['Schema version', event.schema_version],
  ];
  return (
    <dl className="mt-4 space-y-3 wrap-anywhere text-sm">
      {fields.map(([label, value]) => (
        <div key={label}>
          <dt className="font-medium">{label}</dt>
          <dd><Bdi>{value ?? 'Not recorded'}</Bdi></dd>
        </div>
      ))}
      {Array.isArray(changes) && changes.map((change, index) => {
        if (typeof change?.field !== 'string' ||
            ![change.before, change.after].every(value =>
              value === null || ['string', 'boolean', 'number'].includes(typeof value))) return null;
        return (
          <div key={index}>
            <dt className="font-medium"><Bdi>{change.field}</Bdi></dt>
            <dd>
              <Bdi>{JSON.stringify(change.before)}</Bdi>
              <span className="text-muted"> to </span>
              <Bdi>{JSON.stringify(change.after)}</Bdi>
            </dd>
          </div>
        );
      })}
    </dl>
  );
}

export function SystemAudit({ session }: { session?: Session }) {
  const { session: active, status } = useSession();
  const { refusal } = resolveRoute('/system/audit', {
    phone: !!session?.phone, capabilities: session?.capabilities,
  });
  if (!session?.id || !session.orgId || !session.deptId || session.billingOnly || refusal) {
    return <p role="alert">{refusal?.message ?? 'You do not have access to this area.'}</p>;
  }
  // The shell and configuration lane bootstrap independently.
  if (status !== 'authenticated' || !active || session.id !== active.id || session.orgId !== active.orgId ||
      session.deptId !== active.deptId || active.billingOnly || session.supportMode !== active.supportMode ||
      ('generation' in active && (!('generation' in session) || active.generation !== session.generation)) ||
      resolveRoute('/system/audit', { phone: !!active.phone, capabilities: active.capabilities }).refusal) {
    return <p role="alert">Session changed. Reload to see the audit log.</p>;
  }
  const scope = scopedKey(session.orgId, session.deptId, 'audit', session.id);
  return <AuditLog key={JSON.stringify(scope)} scope={scope} session={session} />;
}

function AuditLog({ scope, session }: { scope: ReturnType<typeof scopedKey>; session: Session }) {
  const [binding] = useState(() => bindSessionRead(session));
  const current = useSyncExternalStore(binding.subscribe, binding.current);
  const [draft, setDraft] = useState('');
  const [applied, setApplied] = useState('');
  const [history, setHistory] = useState<AuditCursor[]>([]);
  const [selected, setSelected] = useState<string>();
  const [format, setFormat] = useState<AuditFormat>('csv');
  const [exportState, setExportState] = useState<'idle' | 'busy' | 'failed' | 'truncated'>('idle');
  const download = useRef<AbortController | null>(null);
  useLayoutEffect(() => () => download.current?.abort(), []);

  const pending = draft.trim() !== applied;
  const busy = exportState === 'busy';
  const filters = { q: applied };
  const params = new URLSearchParams({ people: 'false', ...filters });
  const cursor = history.at(-1);
  if (cursor) {
    params.set('before_at', cursor.before_at);
    params.set('before_id', cursor.before_id);
  }
  const query = useQuery({
    queryKey: [...scope, binding.generation, params.toString()],
    retry: false, gcTime: 0, staleTime: 0, enabled: current,
    refetchOnWindowFocus: !busy, refetchOnReconnect: !busy,
    queryFn: async ({ signal }) => {
      const response = await binding.get(`/api/audit?${params}`, 'application/json', signal);
      binding.check(signal);
      const page: AuditPage = await response.json();
      binding.check(signal);
      if (!Array.isArray(page.events) || typeof page.has_more !== 'boolean' ||
          page.events.some(event => event.department_id !== session.deptId)) {
        throw new Error('Invalid audit response');
      }
      const next = page.next_cursor;
      if (!page.has_more) return { events: page.events, next: null };
      if (!next || typeof next === 'string' || !next.before_at || !next.before_id) {
        throw new Error('Invalid audit cursor');
      }
      return { events: page.events, next };
    },
  });
  if (!current) return <p role="alert">Session changed. Reload to see the audit log.</p>;

  const denied = query.error instanceof ApiError && [401, 403].includes(query.error.status);
  const failed = exportState === 'failed' || query.isError;
  const rows = failed ? undefined : query.data?.events;
  const next = query.data?.next;
  const detail = rows?.find(row => row.id === selected);
  const canExport = !!rows?.length && !pending && !busy && !query.isFetching;
  const exportHint = pending ? 'Apply the search first' : failed ? 'Reload the audit log first'
    : query.isFetching ? 'Loading events' : busy ? 'Export in progress' : 'No events to export';

  async function exportResults() {
    if (!canExport || download.current) return;
    const controller = new AbortController();
    download.current = controller;
    setExportState('busy');
    try {
      const truncated = await downloadAudit(binding, format, new URLSearchParams(filters), controller.signal);
      setExportState(truncated ? 'truncated' : 'idle');
    } catch {
      if (!controller.signal.aborted) setExportState('failed');
    } finally {
      download.current = null;
    }
  }

  const columns: ColumnDef<AuditRow>[] = [
    {
      id: 'when', header: 'Time',
      cell: ({ row: { original } }) => (
        <time dateTime={original.created_at}>{formatDateTime(original.created_at, timeZone)}</time>
      ),
    },
    {
      id: 'actor', header: 'Actor',
      cell: ({ row }) => <Bdi>{row.original.actor_display_name || 'Account not available'}</Bdi>,
    },
    {
      id: 'change', header: 'Change',
      cell: ({ row: { original } }) => <Bdi className="wrap-anywhere">{original.summary || original.action}</Bdi>,
    },
    {
      id: 'outcome', header: 'Outcome',
      cell: ({ row }) => <Outcome value={row.original.outcome} />,
    },
    {
      id: 'details', header: 'Details',
      cell: ({ row: { original } }) => (
        <Button aria-label={`Open ${original.summary || original.action}`} onClick={() => setSelected(original.id)}>
          Open
        </Button>
      ),
    },
  ];
  return (
    <CollectionPage
      title="Audit log"
      search={
        <form className="flex flex-wrap items-center gap-2" role="search" onSubmit={event => {
          event.preventDefault();
          if (busy) return;
          setExportState('idle');
          setSelected(undefined);
          setHistory([]);
          setApplied(draft.trim());
          if (!pending && !cursor) void query.refetch();
        }}>
          <Input className="min-w-0 flex-1" type="search" aria-label="Search audit log" placeholder="Search audit events"
            maxLength={200} value={draft} disabled={busy} onChange={event => setDraft(event.target.value)} />
          <Button type="submit" disabled={busy}>Search</Button>
          {pending && <span role="status" className="text-sm text-muted">Search not applied</span>}
        </form>
      }
      actions={
        <>
          {(['csv', 'jsonl'] as const).map(value => (
            <Button key={value} aria-pressed={format === value} disabled={busy}
              variant={format === value ? 'primary' : 'secondary'} onClick={() => setFormat(value)}>
              {value.toUpperCase()}
            </Button>
          ))}
          <Button busy={busy} disabled={!canExport} onClick={exportResults}
            disabledWhy={exportHint}>
            Export
          </Button>
        </>
      }
    >
      <div className="mt-4 space-y-3">
        {failed ? (
          <p role="alert" className="text-err">
            {denied ? 'Audit access denied.' : exportState === 'failed'
              ? 'Export failed. Search again to reload the log.'
              : 'Could not load the audit log. Search again.'}
          </p>
        ) : !rows ? <p role="status">Loading…</p>
          : rows.length ? <DataTable columns={columns} data={rows} getRowId={row => row.id} />
          : <p role="status">No matching events</p>}
        {exportState === 'truncated' && (
          <p role="alert">Only the newest matching events were exported. Narrow the search for fewer results.</p>
        )}
        {(cursor || next) && !failed && (
          <nav aria-label="Audit pages" className="flex items-center gap-2">
            <Button disabled={!cursor || busy || pending || query.isFetching}
              onClick={() => setHistory(history.slice(0, -1))}>Newer</Button>
            <span role="status">Page {history.length + 1}</span>
            <Button disabled={!next || busy || pending || query.isFetching}
              onClick={() => next && setHistory([...history, next])}>Older</Button>
          </nav>
        )}
      </div>
      {detail && (
        <DetailsPanel open kind="audit" title="Audit entry" onClose={() => setSelected(undefined)}>
          <AuditDetails event={detail} />
        </DetailsPanel>
      )}
    </CollectionPage>
  );
}
