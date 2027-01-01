// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { afterEach, expect, it, vi } from 'vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { PlatformOrganisation, SupportGrantView } from '../../contracts/types';
import type { Session } from '../../core/auth/session';
import { formatDateTime } from '../../core/i18n';
import { AccessSupport } from './access';
import { ConsoleOrganisations } from './system';

const root = '/api/platform/organisations';
const target = root + '/other';
const access = '/api/support-access';
const operator = { id: 'op', orgId: 'home', capabilities: ['platform.organisations'] };
const approver = { ...operator, id: 'reviewer', capabilities: ['support.decide'] };
const created_at = '2026-01-01T12:00:00Z';
const org: PlatformOrganisation = {
  id: 'other', name: 'Harbour', own: false, departments: 1, sign_ins: 2, last_sign_in_at: null,
  timezone: 'Europe/Dublin', week_start: 1, created_at, paused_at: null, paused_reason: null, first_admin: null,
};
const grant: SupportGrantView = {
  id: 'request', mine: false, department: 'Warehouse', hours: 4, state: 'pending', created_at,
  expires_at: null, ended_at: null, decided_at: null, decided_by: null, reason: 'Check roster', requested_by: 'Alex',
};
const listing = { organisations: [org], total: 1 };
const detail = { organisation: org, events: [], department_admins: null, pause_billed: false };
const empty = { grants: [], departments: [] };
const reply = (data: unknown, status = 200) => Promise.resolve(Response.json(data, { status }));
const click = async (name: string) => fireEvent.click(await screen.findByRole('button', { name }));
const fill = (name: string, value: string) => fireEvent.change(screen.getByLabelText(name), { target: { value } });

function show(session: Session, Page = ConsoleOrganisations) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = (value: Session) => <QueryClientProvider client={client}><Page session={value} /></QueryClientProvider>;
  const { rerender } = render(view(session));
  return (value: Session) => rerender(view(value));
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it('uses server search and opaque cursors, opening detail only for the selected organisation', async () => {
  const fetchMock = vi.spyOn(globalThis, 'fetch')
    .mockImplementationOnce(() => reply({ ...listing, next_cursor: 'a+b' }))
    .mockImplementationOnce(() => reply({ organisations: [org, { ...org, name: 'North', id: 'north' }], total: 2 }))
    .mockImplementationOnce(() => reply(listing))
    .mockImplementationOnce(() => reply({ ...detail, organisation: { ...org, own: true } }));
  show(operator);
  await screen.findByText('Harbour');
  await click('More organisations');
  await screen.findByText('North');
  expect(screen.getAllByText('Harbour')).toHaveLength(1);
  fill('Search organisations', 'Harbour & Co');
  await click('Search');
  await click('Manage');
  await screen.findByText('Europe/Dublin');
  expect(screen.queryByText('Pause')).toBeNull();
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
    root, root + '?cursor=a%2Bb', root + '?search=Harbour+%26+Co', target,
  ]);
});

const legacyReason = 'Synthetic private pause note';
it.each([null, legacyReason])('keeps paused_reason (%s) private across receipt, list and detail', async paused_reason => {
  const paused_at = '2026-03-05T09:15:00Z';
  let current = org;
  const posts: unknown[] = [];
  let release!: () => void;
  const refreshed = new Promise<void>(resolve => { release = resolve; });
  const pausedReads = new Set<string>();
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
    if (init?.method === 'POST') {
      posts.push([url, JSON.parse(String(init.body))]);
      current = current.paused_at ? org : { ...org, paused_at, paused_reason };
      return reply({ organisation: current });
    }
    if (current.paused_at) {
      pausedReads.add(String(url));
      await refreshed;
    }
    if (url === root) return reply({ ...listing, organisations: [current] });
    return reply(url === target ? { ...detail, organisation: current, pause_billed: !!current.paused_at } : empty);
  });
  show(operator);
  await click('Manage');
  await click('Pause');
  expect(screen.getByRole('button', { name: 'Confirm pause' })).toBeDisabled();
  fill('Reason', '  Agreement ended  ');
  fireEvent.click(screen.getByLabelText('Bill during pause'));
  expect(posts).toEqual([]);
  await click('Confirm pause');
  // Check the receipt in isolation before either refreshed read can replace it.
  await waitFor(() => expect([...pausedReads]).toEqual(expect.arrayContaining([root, target])));
  expect(document.body.innerHTML).not.toContain(legacyReason);
  release();
  expect(await within(screen.getByRole('table')).findByText('Paused')).toBeVisible();
  expect(await screen.findByText(`Paused ${formatDateTime(paused_at, org.timezone)} · Billed`)).toBeVisible();
  expect(document.body.innerHTML).not.toContain(legacyReason);
  await click('Reactivate');
  expect(screen.getByLabelText('Reason')).toHaveValue('');
  expect(screen.getByRole('button', { name: 'Confirm reactivation' })).toBeDisabled();
  fill('Reason', 'Renewed');
  await click('Confirm reactivation');
  await screen.findByRole('button', { name: 'Pause' });
  expect(document.body.innerHTML).not.toContain(legacyReason);
  expect(posts).toEqual([
    [target + '/pause', { reason: 'Agreement ended', billed: true }],
    [target + '/reactivate', { reason: 'Renewed' }],
  ]);
});

it('advances both support cursors independently, skipping repeated first pages and redacting free text', async () => {
  const path = target + '/support';
  const fetchMock = vi.spyOn(globalThis, 'fetch')
    .mockImplementationOnce(() => reply(listing))
    .mockImplementationOnce(() => reply(detail))
    .mockImplementationOnce(() => reply({ departments: [{ id: 'a', name: 'East' }], grants: [grant],
      next_cursor: 'g', departments_next_cursor: 'd' }))
    .mockImplementationOnce(() => reply({ departments: [{ id: 'b', name: 'West' }],
      grants: [{ ...grant, mine: true, id: 'other', department: 'Yard' }], departments_next_cursor: 'd2' }))
    .mockImplementationOnce(() => reply({ departments: [{ id: 'c', name: 'South' }], grants: [grant], next_cursor: 'g' }));
  show(operator);
  await click('Manage');
  await click('More support records');
  await screen.findByText('Yard');
  await click('More support records');
  await screen.findByText('South');
  expect(screen.getAllByText('Warehouse')).toHaveLength(1);
  expect(screen.getAllByText('Withdraw')).toHaveLength(1);
  expect(screen.queryByText(/Check roster|Alex|More support records|Approve/)).toBeNull();
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
    root, target, path, path + '?cursor=g&department_cursor=d', path + '?department_cursor=d2',
  ]);
});

it('restricts decisions to eligible grants, surfaces refusals and removes denied content', async () => {
  const grants = [grant, { ...grant, id: 'mine', mine: true }, { ...grant, id: 'done', state: 'ended' }];
  const fetchMock = vi.spyOn(globalThis, 'fetch')
    .mockImplementationOnce(() => reply({ grants }))
    .mockImplementationOnce(() => reply({ error: { message: 'Access denied' } }, 403));
  show(approver, AccessSupport);
  await click('Approve');
  expect(screen.getAllByText('Check roster')).toHaveLength(3);
  fill('Reason', 'Verified issue');
  await click('Confirm approval');
  expect(await screen.findByRole('alert')).toHaveTextContent('Access denied');
  expect(screen.queryByText('Warehouse')).toBeNull();
  const [url, init] = fetchMock.mock.calls[1];
  expect(url).toBe(access + '/request/approve');
  expect(JSON.parse(String(init?.body))).toEqual({ reason: 'Verified issue' });
});

it('drops the open panel on permission loss and never fetches for restricted sessions', async () => {
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(() => reply(listing));
  for (const flag of [{ phone: true }, { billingOnly: true }, { supportMode: true }, { capabilities: [] }]) {
    show({ ...operator, ...flag });
    show({ ...approver, ...flag }, AccessSupport);
  }
  expect(fetchMock).not.toHaveBeenCalled();
  const update = show(operator);
  await click('Manage');
  update(approver);
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.queryByText('Harbour')).toBeNull();
});

it('withdraws only the operator’s own request and sends the entered reason to the grant endpoint', async () => {
  const path = target + '/support';
  let changed = false;
  const mine = { ...grant, mine: true, reason: null, requested_by: null };
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation((url, init) => {
    if (url === root) return reply(listing);
    if (url === target) return reply(detail);
    if (init?.method === 'POST') {
      changed = true;
      return reply({ grants: [{ ...mine, state: 'ended' }] });
    }
    return reply({ departments: [], grants: [{ ...mine, state: changed ? 'ended' : 'pending' }] });
  });
  show(operator);
  await click('Manage');
  await click('Withdraw');
  fill('Reason', 'Issue resolved');
  await click('Confirm withdrawal');
  await screen.findByText('ended');
  const posts = fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST');
  expect(posts.map(([url, init]) => [url, JSON.parse(String(init?.body))])).toEqual([
    [path + '/request/end', { reason: 'Issue resolved' }],
  ]);
});

it('clears sensitive grant data if a read after a successful decision is refused', async () => {
  const fetchMock = vi.spyOn(globalThis, 'fetch')
    .mockImplementationOnce(() => reply({ grants: [grant] }))
    .mockImplementationOnce(() => reply({ grants: [{ ...grant, state: 'declined' }] }))
    .mockImplementationOnce(() => reply({ error: { message: 'Session ended' } }, 401));
  show(approver, AccessSupport);
  await click('Decline');
  fill('Reason', 'Insufficient detail');
  await click('Confirm decline');
  expect(await screen.findByRole('alert')).toHaveTextContent('Session ended');
  expect(screen.queryByText('Check roster')).toBeNull();
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([access, access + '/request/decline', access]);
});

it('stops paging departments while grants continue and does not render redacted history', async () => {
  const fetchMock = vi.spyOn(globalThis, 'fetch')
    .mockImplementationOnce(() => reply(listing))
    .mockImplementationOnce(() => reply({ ...detail, events: [
      { id: 'e', created_at, action: 'organisation.create', actor: 'Hidden actor', reason: 'Hidden note' },
    ] }))
    .mockImplementationOnce(() => reply({ departments: [{ id: 'd', name: 'North' }], grants: [grant], next_cursor: 'g2' }))
    .mockImplementationOnce(() => reply({ departments: [{ id: 'd2', name: 'Ignore' }], departments_next_cursor: 'd3',
      grants: [{ ...grant, id: 'second', department: 'Central' }] }));
  show(operator);
  await click('Manage');
  await click('More support records');
  await screen.findByText('Central');
  expect(screen.queryByText(/Hidden|Ignore|More support records/)).toBeNull();
  expect(fetchMock.mock.calls.at(-1)?.[0]).toBe(target + '/support?cursor=g2');
});

it('never replays an uncertain decision or looks it up as a generic command', async () => {
  const fetchMock = vi.spyOn(globalThis, 'fetch')
    .mockImplementationOnce(() => reply({ grants: [{ ...grant, state: 'active', expires_at: created_at }] }))
    .mockRejectedValueOnce(new TypeError());
  show(approver, AccessSupport);
  await click('End access');
  fill('Reason', 'Issue resolved');
  await click('Confirm end of access');
  expect(await screen.findByRole('alert')).toHaveTextContent('Reload before trying again');
  expect(screen.getByRole('button', { name: 'Confirm end of access' })).toBeDisabled();
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([access, access + '/request/end']);
});
