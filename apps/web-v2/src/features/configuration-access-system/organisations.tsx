import { useCallback, useState } from 'react';
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  LIMITS, type Decision as DecisionInput, type PlatformOrganisation, type PlatformOrganisationDetail,
  type PlatformOrganisationList, type PlatformOrganisationPause,
  type PlatformSupport, type SupportGrantList, type SupportGrantView,
} from '../../contracts/types';
import { ApiError, getSessionGeneration, request } from '../../core/api/client';
import type { Session } from '../../core/auth/session';
import { formatDateTime } from '../../core/i18n';
import { scopedKey } from '../../core/query/client';
import { resolveRoute } from '../../routes/manifest';
import { Bdi, Button, Checkbox, Input, StatusBadge, Textarea } from '../../ui/primitives';
import { CollectionPage } from '../../ui/shared/CollectionPage';
import { DataTable } from '../../ui/shared/DataTable';
import { DetailsPanel } from '../../ui/shared/RecordDetail';

const organisations = '/api/platform/organisations';
const supportAccess = '/api/support-access';
const reads = { retry: false, gcTime: 0, staleTime: 0 } as const;
type Scope = {
  key: ReturnType<typeof scopedKey>;
  send: <T>(path: string, body?: DecisionInput | PlatformOrganisationPause) => Promise<T>;
};

export function ConsoleOrganisations({ session }: { session?: Session }) {
  return <Management session={session} path="/console/organisations" />;
}

export function AccessSupport({ session }: { session?: Session }) {
  return <Management session={session} path="/access/support" />;
}

function Management({ session, path }: { session?: Session; path: string }) {
  const { refusal } = resolveRoute(path, { phone: !!session?.phone, capabilities: session?.capabilities });
  if (!session || refusal || session.billingOnly || session.supportMode)
    return <p role="alert">{refusal?.message ?? 'You do not have access to this area.'}</p>;

  const generation = getSessionGeneration();
  const scope = scopedKey(session.orgId, session.deptId, path, session.id, generation);
  return <Authorised key={JSON.stringify(scope)} scope={scope} generation={generation} platform={path === '/console/organisations'} />;
}

function Authorised({ scope, generation, platform }: { scope: Scope['key']; generation: number; platform: boolean }) {
  const [denial, setDenial] = useState<string>();
  function checkSession() {
    if (generation !== getSessionGeneration())
      throw new ApiError(401, { code: 'SESSION_CHANGED', message: 'Session changed. Reload to continue.' });
  }
  const send: Scope['send'] = async <T,>(path: string, body?: DecisionInput | PlatformOrganisationPause) => {
    try {
      checkSession();
      // These endpoints do not issue /api/commands receipts. Never replay a decision.
      const result = await request<T>(path, body ? {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      } : { cache: 'no-store' });
      checkSession();
      if (!result || typeof result !== 'object') throw new Error();
      return result;
    } catch (error) {
      if (error instanceof ApiError && (error.status === 401 || error.status === 403))
        setDenial(error.refusal.message || 'Access denied.');
      throw error;
    }
  };
  if (denial) return <p role="alert">{denial}</p>;
  const access = { key: scope, send };
  return platform ? <Organisations access={access} /> : <SupportRequests access={access} />;
}

function failed(error: unknown) {
  return <p role="alert" className="text-err">
    {error instanceof ApiError ? error.refusal.message : 'Could not confirm the result. Reload before trying again.'}
  </p>;
}

function unique<T extends { id: string }>(items: T[]) {
  return Array.from(new Map(items.map(item => [item.id, item])).values());
}

function pageUrl(path: string, values: Record<string, string | null | undefined>) {
  const params = new URLSearchParams();
  for (const [name, value] of Object.entries(values)) if (value) params.set(name, value);
  return params.size ? path + '?' + params : path;
}

function status(org: PlatformOrganisation) {
  return <StatusBadge status={org.paused_at ? 'warn' : 'ok'}>{org.paused_at ? 'Paused' : 'Active'}</StatusBadge>;
}

function Organisations({ access }: { access: Scope }) {
  const [search, setSearch] = useState('');
  const [selected, setSelected] = useState<string>();
  const close = useCallback(() => setSelected(undefined), []);
  const query = useInfiniteQuery({
    ...reads, queryKey: [...access.key, organisations, search],
    initialPageParam: '',
    queryFn: async ({ pageParam }) => {
      const page = await access.send<PlatformOrganisationList>(pageUrl(organisations, { search, cursor: pageParam }));
      if (!Array.isArray(page.organisations)) throw new Error();
      return page;
    },
    getNextPageParam: page => page.next_cursor,
  });
  const rows = unique(query.data?.pages.flatMap(page => page.organisations) ?? []);
  return <CollectionPage title="Organisations" search={
    <form className="flex gap-2" onSubmit={event => {
      event.preventDefault();
      close();
      setSearch(String(new FormData(event.currentTarget).get('search')).trim());
    }}>
      <Input name="search" aria-label="Search organisations" placeholder="Search organisations"
        maxLength={LIMITS.PLATFORM_ORGANISATION_LIMITS.max_search} type="search" />
      <Button type="submit">Search</Button>
    </form>
  }>
    {query.error ? failed(query.error) : query.isPending ? <p role="status">Loading…</p> :
      !rows.length ? <p role="status">No organisations found.</p> : <>
        <DataTable data={rows} getRowId={row => row.id} columns={[
          { accessorKey: 'name', header: 'Organisation', cell: ({ row }) =>
            <><Bdi>{row.original.name}</Bdi>{row.original.own && ' (yours)'}</> },
          { accessorKey: 'paused_at', header: 'Status', cell: ({ row }) => status(row.original) },
          { accessorKey: 'departments', header: 'Departments' },
          { accessorKey: 'sign_ins', header: 'People with access' },
          { accessorKey: 'last_sign_in_at', header: 'Last sign-in', cell: ({ row }) =>
            row.original.last_sign_in_at ? formatDateTime(row.original.last_sign_in_at, row.original.timezone) : '—' },
          { id: 'actions', header: 'Actions', cell: ({ row }) =>
            <Button onClick={() => setSelected(row.original.id)}>Manage</Button> },
        ]} />
        {query.hasNextPage && <Button busy={query.isFetching} onClick={() => void query.fetchNextPage()}>
          More organisations
        </Button>}
        {selected && <DetailsPanel open title="Organisation management" kind="organisations" onClose={close}>
          <OrganisationDetail key={selected} id={selected} access={access} />
        </DetailsPanel>}
      </>}
  </CollectionPage>;
}

const eventLabels: Record<string, string> = {
  'organisation.create': 'Created', 'organisation.pause': 'Paused',
  'organisation.reactivate': 'Reactivated', 'account.resend': 'Invitation reissued',
};

function OrganisationDetail({ id, access }: { id: string; access: Scope }) {
  const path = organisations + '/' + encodeURIComponent(id);
  const query = useQuery({
    ...reads, queryKey: [...access.key, path],
    queryFn: () => access.send<PlatformOrganisationDetail>(path),
  });
  if (query.error) return failed(query.error);
  if (!query.data) return <p role="status">Loading organisation…</p>;
  const { organisation: org, events, pause_billed } = query.data;
  if (org?.id !== id || !Array.isArray(events) || typeof org.own !== 'boolean' ||
      typeof pause_billed !== 'boolean') return failed(null);
  return <div className="mt-4 space-y-4 break-words text-sm">
    <h3 className="font-semibold"><Bdi>{org.name}</Bdi> {status(org)}</h3>
    <p>{org.timezone}</p>
    <p>Created {formatDateTime(org.created_at, org.timezone)}</p>
    {org.paused_at && <p>Paused {formatDateTime(org.paused_at, org.timezone)} · {pause_billed ? 'Billed' : 'Unbilled'}</p>}
    {org.own ? <p>Your organisation</p> : <>
      <Decision key={org.paused_at} access={access} path={path}
        actions={org.paused_at ? ['reactivate'] : ['pause']} billed={pause_billed} />
      <PlatformGrants access={access} path={path + '/support'} />
    </>}
    {!!events.length && <details>
      <summary className="cursor-pointer">History ({events.length})</summary>
      <ul>{events.map(event => <li className="py-2" key={event.id}>
        {eventLabels[event.action] ?? event.action} · {formatDateTime(event.created_at, org.timezone)}
      </li>)}</ul>
    </details>}
  </div>;
}

type Cursors = { cursor?: string | null; department_cursor?: string | null };

function PlatformGrants({ access, path }: { access: Scope; path: string }) {
  const query = useInfiniteQuery({
    ...reads, queryKey: [...access.key, path], initialPageParam: {} as Cursors,
    queryFn: async ({ pageParam }) => {
      const page = await access.send<PlatformSupport>(pageUrl(path, pageParam));
      if (!Array.isArray(page.grants) || !Array.isArray(page.departments)) throw new Error();
      // An omitted cursor restarts that list. Ignore its first page once that side is exhausted.
      const grantsDone = pageParam.cursor === null;
      const departmentsDone = pageParam.department_cursor === null;
      return {
        grants: grantsDone ? [] : page.grants,
        departments: departmentsDone ? [] : page.departments,
        cursor: grantsDone ? null : page.next_cursor ?? null,
        department_cursor: departmentsDone ? null : page.departments_next_cursor ?? null,
      };
    },
    getNextPageParam: ({ cursor, department_cursor }) =>
      cursor || department_cursor ? { cursor, department_cursor } : undefined,
  });
  if (query.error) return failed(query.error);
  if (!query.data) return <p role="status">Loading support access…</p>;
  const grants = unique(query.data.pages.flatMap(page => page.grants));
  const departments = unique(query.data.pages.flatMap(page => page.departments));
  return <section className="space-y-2">
    <h3 className="font-semibold">Support access</h3>
    <details>
      <summary className="cursor-pointer">Departments ({departments.length})</summary>
      <ul>{departments.map(item => <li key={item.id}><Bdi>{item.name}</Bdi></li>)}</ul>
    </details>
    <Grants grants={grants} access={access} path={path} />
    {query.hasNextPage && <Button busy={query.isFetching} onClick={() => void query.fetchNextPage()}>
      More support records
    </Button>}
  </section>;
}

function SupportRequests({ access }: { access: Scope }) {
  const query = useQuery({
    ...reads, queryKey: [...access.key, supportAccess],
    queryFn: async () => {
      const page = await access.send<SupportGrantList>(supportAccess);
      if (!Array.isArray(page.grants)) throw new Error();
      return unique(page.grants);
    },
  });
  const [filter, setFilter] = useState('');
  return <CollectionPage title="Support access" search={
    <Input aria-label="Search support access" placeholder="Search departments" type="search"
      value={filter} onChange={event => setFilter(event.target.value)} />
  }>
    {query.error ? failed(query.error) : !query.data ? <p role="status">Loading…</p> :
      <Grants access={access} path={supportAccess} grants={query.data.filter(grant =>
        grant.department.toLowerCase().includes(filter.trim().toLowerCase()))} />}
  </CollectionPage>;
}

function grantActions(grant: SupportGrantView, local: boolean): Action[] {
  if (grant.state === 'active' && (local || grant.mine === true)) return ['end'];
  if (grant.state !== 'pending') return [];
  if (grant.mine === true) return ['end'];
  return local && grant.mine === false ? ['approve', 'decline'] : [];
}

function grantTime(grant: SupportGrantView) {
  if (grant.ended_at) return 'Ended ' + formatDateTime(grant.ended_at);
  if (grant.expires_at) return 'Until ' + formatDateTime(grant.expires_at);
  return 'Requested ' + formatDateTime(grant.created_at);
}

function Grants({ grants, access, path }: { grants: SupportGrantView[]; access: Scope; path: string }) {
  const local = path === supportAccess;
  if (!grants.length) return <p role="status">No support requests.</p>;
  return <ul className="divide-y divide-line text-sm">{grants.map(grant => {
    const actions = grantActions(grant, local);
    return <li key={grant.id} className="flex flex-wrap items-center justify-between gap-3 py-3">
      <div className="min-w-0 space-y-1 break-words">
        <strong><Bdi>{grant.department}</Bdi></strong>{' '}
        <StatusBadge status={grant.state === 'pending' ? 'warn' : 'neutral'}>{grant.state}</StatusBadge>
        <p>{grant.hours} h · {grantTime(grant)} UTC</p>
        {local && <><p><Bdi>{grant.requested_by}</Bdi></p><p><Bdi>{grant.reason}</Bdi></p></>}
      </div>
      {!!actions.length && <Decision access={access} key={grant.state} actions={actions}
        withdraw={grant.state === 'pending'} path={path + '/' + encodeURIComponent(grant.id)} />}
    </li>;
  })}</ul>;
}

const minReason = 3;
const labels = {
  pause: ['Pause', 'Confirm pause'], reactivate: ['Reactivate', 'Confirm reactivation'],
  approve: ['Approve', 'Confirm approval'], decline: ['Decline', 'Confirm decline'],
  end: ['End access', 'Confirm end of access'],
};
type Action = keyof typeof labels;

function Decision({ access, path, actions, billed, withdraw }: {
  access: Scope; path: string; actions: Action[]; billed?: boolean; withdraw?: boolean;
}) {
  const [action, setAction] = useState<Action>();
  const [reason, setReason] = useState('');
  const [bill, setBill] = useState(billed);
  const client = useQueryClient();
  const label = (step: Action) => step === 'end' && withdraw ? ['Withdraw', 'Confirm withdrawal'] : labels[step];
  const refresh = () => client.invalidateQueries({ queryKey: access.key });
  const save = useMutation({
    gcTime: 0, retry: false,
    mutationFn: (step: Action) => access.send(path + '/' + step, {
      reason: reason.trim(), ...(step === 'pause' ? { billed: bill } : {}),
    }),
    onError: async error => {
      if (error instanceof ApiError && [404, 409].includes(error.status)) await refresh();
    },
    onSuccess: async () => {
      await refresh();
      setAction(undefined);
      setReason('');
    },
  });
  if (!action || !actions.includes(action)) return <div className="flex gap-2">
    {actions.map(step => <Button key={step} onClick={() => setAction(step)}>{label(step)[0]}</Button>)}
  </div>;
  const uncertain = save.error && (!(save.error instanceof ApiError) || save.error.status >= 500);
  return <div className="grid gap-2">
    {action === 'approve' && <p>Read-only access includes names, rotas, drafts, wishes, feedback, screenshots and audit records. Leave reasons and billing stay hidden.</p>}
    {action === 'pause' && <>
      <p>Pausing blocks sign-ins, sessions and calendar feeds and holds background work.</p>
      <Checkbox label="Bill during pause" disabled={save.isPending} checked={bill} onCheckedChange={setBill} />
    </>}
    {action === 'end' && !withdraw && <p>Access ends immediately.</p>}
    <label>Reason<Textarea required value={reason} disabled={save.isPending}
      placeholder={`At least ${minReason} characters`}
      minLength={minReason} maxLength={500} onChange={event => setReason(event.target.value)} /></label>
    {save.error && failed(uncertain ? null : save.error)}
    <div className="flex flex-wrap gap-2">
      <Button variant="primary" busy={save.isPending} disabled={!!uncertain || reason.trim().length < minReason}
        onClick={() => save.mutate(action)}>{label(action)[1]}</Button>
      <Button disabled={save.isPending} onClick={() => {
        save.reset(); setAction(undefined); setReason(''); setBill(billed);
      }}>Cancel</Button>
    </div>
  </div>;
}
