// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import type { AuditPage, AuditRow } from '../../contracts/types';
import { clearSession, getSessionGeneration, request, switchSession } from '../../core/api/client';
import { bootstrapSession, SessionProvider, type Session } from '../../core/auth/session';
import { SystemAudit } from './system';

const event: AuditRow = {
  id: 'event-one', revision: 1, action: 'shift.update', kind: 'shift',
  created_at: '2026-10-03T06:00:00+00:00', department_id: 'dept',
  actor_id: 'person-one', actor_display_name: 'Synthetic planner',
  target_type: 'shift', target_id: 'shift-one', target_label: 'Morning',
  summary: 'Updated Morning', reason: 'Synthetic revision', correlation_id: 'ref-one',
  detail: { changes: [{ field: 'places', before: 0, after: 1 }], opaque: 'Do not echo' },
  outcome: 'denied', schema_version: 1,
};
const cursor = { before_at: event.created_at, before_id: event.id };
function page(events: AuditRow[], next_cursor: AuditPage['next_cursor'] = null) {
  return Response.json({
    events, has_more: !!next_cursor, next_cursor, offset: 0, limit: 100,
    people: [], person_id: null,
  } satisfies AuditPage);
}

let session: Session;
const get = vi.fn<typeof fetch>();
const save = vi.fn();
const blobUrl = vi.fn(() => 'blob:audit');
beforeEach(async () => {
  vi.stubGlobal('fetch', get);
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    save(this.download, this.href);
  });
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = blobUrl;
    static revokeObjectURL = vi.fn();
  });
  get.mockResolvedValueOnce(Response.json({
    identity_id: 'reader', organisation: { id: 'org' }, department: { id: 'dept' },
    permissions: ['audit.read'],
  }, { headers: { 'X-Session-Id': 'reader-session' } }));
  session = await bootstrapSession();
  get.mockClear();
});
afterEach(() => {
  cleanup();
  clearSession();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  get.mockReset();
  save.mockClear();
  blobUrl.mockClear();
});

function show(current = session) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = (value: Session) => (
    <QueryClientProvider client={client}>
      <SessionProvider value={session}><SystemAudit session={value} /></SessionProvider>
    </QueryClientProvider>
  );
  const { rerender } = render(view(current));
  return (value: Session) => rerender(view(value));
}
const button = (name: string) => screen.getByRole('button', { name });
const edit = (value: string) => fireEvent.change(screen.getByLabelText('Search audit log'), { target: { value } });

it('shows projected event fields and keeps legacy outcomes unknown', async () => {
  get.mockResolvedValueOnce(page([event, {
    ...event, id: 'missing', outcome: undefined, actor_display_name: null, summary: 'Older entry',
  }, {
    ...event, id: 'legacy', outcome: null, schema_version: null, target_type: null,
    actor_display_name: null, summary: null, action: 'shift.create', detail: {},
  }]));
  show();
  expect(await screen.findByText('Updated Morning')).toBeVisible();
  expect(screen.getByText('Synthetic planner').tagName).toBe('BDI');
  expect(screen.getByText('Denied')).toBeVisible();
  expect(screen.getAllByText('Not recorded')).toHaveLength(2);
  expect(screen.getByText('shift.create')).toBeVisible();
  expect(screen.queryByText('ref-one')).toBeNull();
  fireEvent.click(screen.getAllByRole('button', { name: /Open/ })[0]);
  expect(screen.getByText('ref-one')).toBeVisible();
  expect(screen.getByText('Synthetic revision')).toBeVisible();
  expect(screen.getByText('shift-one')).toBeVisible();
  expect(screen.getByText('places')).toBeVisible();
  expect(screen.getByText('0')).toBeVisible();
  expect(screen.queryByText(/Do not echo/)).toBeNull();
});

it('disables export immediately when the search no longer matches the server result', async () => {
  get.mockResolvedValueOnce(page([event]));
  show();
  await screen.findByRole('table');
  expect(button('Export')).toBeEnabled();
  edit('different');
  expect(button('Export')).toBeDisabled();
  expect(get).toHaveBeenCalledTimes(1);
});

it('pages with both cursor fields and exports the applied search across pages, byte for byte', async () => {
  const term = 'R&D + 50%';
  const first = '/api/audit?people=false&q=R%26D+%2B+50%25';
  const data = ['time,action\n06:00,shift.update\n', '{"id": "one"}\n'];
  get.mockResolvedValueOnce(page([event]))
    .mockResolvedValueOnce(page([{ ...event, summary: 'First matching event' }], cursor))
    .mockResolvedValueOnce(page([{ ...event, id: 'two', summary: 'Older match', outcome: 'failure' }]))
    .mockResolvedValueOnce(new Response(data[0], { headers: { 'Content-Type': 'text/csv; charset=utf-8' } }))
    .mockResolvedValueOnce(new Response(data[1], { headers: { 'Content-Type': 'application/x-ndjson' } }))
    .mockResolvedValueOnce(page([]));
  show();
  await screen.findByText('Updated Morning');
  edit(` ${term} `);
  fireEvent.click(button('Search'));
  await screen.findByText('First matching event');
  fireEvent.click(button('Older'));
  await screen.findByText('Failure');
  expect(screen.queryByText('First matching event')).toBeNull();
  for (const [index, format] of ['csv', 'jsonl'].entries()) {
    fireEvent.click(button(format.toUpperCase()));
    fireEvent.click(button('Export'));
    await waitFor(() => expect(save).toHaveBeenCalledWith(`audit.${format}`, 'blob:audit'));
    const file = vi.mocked(URL.createObjectURL).mock.calls[index][0] as Blob;
    const text = typeof file.text === 'function' ? file.text() : new Promise(resolve => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.readAsText(file);
    });
    expect(await text).toBe(data[index]);
    await waitFor(() => expect(button('Export')).toBeEnabled());
  }
  edit('absent');
  fireEvent.click(button('Search'));
  await screen.findByText('No matching events');
  expect(button('Export')).toBeDisabled();
  expect(get.mock.calls.map(([url]) => url)).toEqual([
    '/api/audit?people=false&q=', first,
    first + '&before_at=2026-10-03T06%3A00%3A00%2B00%3A00&before_id=event-one',
    '/api/audit.csv?q=R%26D+%2B+50%25', '/api/audit.jsonl?q=R%26D+%2B+50%25',
    '/api/audit?people=false&q=absent',
  ]);
  for (const [, init] of get.mock.calls) {
    expect(new Headers(init?.headers).get('X-Session-Id')).toBe('reader-session');
    expect(init).toMatchObject({ credentials: 'same-origin', cache: 'no-store' });
  }
});

it('drops old results on a denied search and never exports them', async () => {
  get.mockResolvedValueOnce(page([event])).mockResolvedValueOnce(new Response('', { status: 403 }));
  show();
  await screen.findByText('Updated Morning');
  edit('denied');
  fireEvent.click(button('Search'));
  expect(await screen.findByRole('alert')).toHaveTextContent('Audit access denied');
  expect(screen.queryByText('Updated Morning')).toBeNull();
  expect(button('Export')).toBeDisabled();
  expect(get).toHaveBeenCalledTimes(2);
});

it.each([
  { capabilities: [] }, { orgId: '' }, { deptId: undefined }, { id: '' },
  { billingOnly: true }, { phone: true },
  { id: 'other-reader' }, { deptId: 'other-dept' }, { orgId: 'other-org' },
])('does not read or export outside an authorised desktop scope %o', overrides => {
  show({ ...session, ...overrides });
  expect(screen.getByRole('alert')).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Export' })).toBeNull();
  expect(get).not.toHaveBeenCalled();
});

it.each([
  new Response('', { status: 403 }),
  new Response('login', { headers: { 'Content-Type': 'text/html' } }),
  new Response('csv', { headers: { 'Content-Type': 'text/csv', 'X-Session-Id': 'other' } }),
])('refuses denied, non-file and wrong-session exports', async response => {
  get.mockResolvedValueOnce(page([event])).mockResolvedValueOnce(response);
  show();
  await screen.findByText('Updated Morning');
  fireEvent.click(button('Export'));
  expect(await screen.findByRole('alert')).toHaveTextContent('Export failed');
  expect(button('Export')).toBeDisabled();
  expect(blobUrl).not.toHaveBeenCalled();
});

it.each([
  () => clearSession(),
  () => switchSession(session.id, session.orgId),
  () => switchSession('reader-session', 'other-org'),
  () => { session = Object.assign({}, session, { generation: getSessionGeneration() - 1 }); },
])('rejects absent, identity-only, cross-organisation or stale bindings %#', invalidate => {
  invalidate();
  show();
  expect(screen.getByRole('alert')).toHaveTextContent('Session changed');
  expect(get).not.toHaveBeenCalled();
});

it('ignores a delayed header from an unrelated request when exporting', async () => {
  let finish!: (value: Response) => void;
  get.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
    .mockResolvedValueOnce(page([event]))
    .mockResolvedValueOnce(new Response('csv', { headers: { 'Content-Type': 'text/csv' } }));
  const unrelated = request('/api/home');
  show();
  await screen.findByText('Updated Morning');
  finish(Response.json({}, { headers: { 'X-Session-Id': 'other-session' } }));
  await unrelated;
  fireEvent.click(button('Export'));
  await waitFor(() => expect(save).toHaveBeenCalledOnce());
  expect(new Headers(get.mock.calls[2][1]?.headers).get('X-Session-Id')).toBe('reader-session');
});

it('refuses a conflicting session header on the JSON page', async () => {
  const response = page([event]);
  response.headers.set('X-Session-Id', 'other-session');
  get.mockResolvedValueOnce(response);
  show();
  expect(await screen.findByRole('alert')).toBeVisible();
  expect(response.bodyUsed).toBe(false);
  expect(screen.queryByText('Updated Morning')).toBeNull();
});

it('rejects a page from a different department before enabling export', async () => {
  get.mockResolvedValueOnce(page([{ ...event, department_id: 'other-dept' }]));
  show();
  expect(await screen.findByRole('alert')).toHaveTextContent('Could not load');
  expect(button('Export')).toBeDisabled();
  expect(screen.queryByText('Updated Morning')).toBeNull();
});

it('removes loaded data immediately on clear, even if the same session is rebound', async () => {
  get.mockResolvedValueOnce(page([event]));
  show();
  await screen.findByText('Updated Morning');
  act(() => {
    clearSession();
    switchSession('reader-session', 'org');
  });
  expect(screen.getByRole('alert')).toHaveTextContent('Session changed');
  expect(screen.queryByText('Updated Morning')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Export' })).toBeNull();
  expect(get).toHaveBeenCalledOnce();
});

it('discards a file if the binding is cleared while reading its body', async () => {
  const response = new Response('csv', { headers: { 'Content-Type': 'text/csv' } });
  vi.spyOn(response, 'blob').mockImplementation(async () => {
    clearSession();
    return new Blob(['csv']);
  });
  get.mockResolvedValueOnce(page([event])).mockResolvedValueOnce(response);
  show();
  await screen.findByText('Updated Morning');
  fireEvent.click(button('Export'));
  expect(await screen.findByRole('alert')).toHaveTextContent('Session changed');
  expect(response.blob).toHaveBeenCalledOnce();
  expect(blobUrl).not.toHaveBeenCalled();
});

it('discards an export when the session changes during the download', async () => {
  let finish!: (value: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  get.mockResolvedValueOnce(page([event])).mockReturnValueOnce(pending);
  show();
  await screen.findByText('Updated Morning');
  fireEvent.click(button('Export'));
  expect(button('Export')).toBeDisabled();
  act(() => switchSession('other-session', 'org'));
  await act(async () => finish(new Response('csv', { headers: { 'Content-Type': 'text/csv' } })));
  expect(await screen.findByRole('alert')).toHaveTextContent('Session changed');
  expect(blobUrl).not.toHaveBeenCalled();
  expect(screen.queryByText('Updated Morning')).toBeNull();
});

it('never substitutes an export or folded cursor for a raw page cursor', async () => {
  get.mockResolvedValueOnce(page([event], 'unrelated-cursor'));
  show();
  expect(await screen.findByRole('alert')).toHaveTextContent('Could not load');
  expect(button('Export')).toBeDisabled();
});

it('discards an old page when a later search finishes first', async () => {
  let finish!: (value: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  get.mockReturnValueOnce(pending).mockResolvedValueOnce(page([{ ...event, outcome: 'success' }]));
  show();
  expect(button('Export')).toBeDisabled();
  edit('current');
  fireEvent.click(button('Search'));
  await screen.findByText('Success');
  await act(async () => finish(page([event])));
  expect(screen.queryByText('Denied')).toBeNull();
  expect(button('Export')).toBeEnabled();
});

it('drops the rows and cancels pending exports when the role changes', async () => {
  let finish!: (value: Response) => void;
  const pending = new Promise<Response>(resolve => { finish = resolve; });
  get.mockResolvedValueOnce(page([event])).mockReturnValueOnce(pending);
  const changeSession = show();
  await screen.findByText('Updated Morning');
  fireEvent.click(button('Export'));
  changeSession({ ...session, capabilities: [] });
  expect(get.mock.calls[1][1]?.signal?.aborted).toBe(true);
  await act(async () => finish(new Response('csv', { headers: { 'Content-Type': 'text/csv' } })));
  expect(screen.queryByText('Updated Morning')).toBeNull();
  expect(blobUrl).not.toHaveBeenCalled();
});

it('surfaces server truncation without sending a raw page cursor to the export', async () => {
  get.mockResolvedValueOnce(page([event], cursor)).mockResolvedValueOnce(new Response('csv', {
    headers: { 'Content-Type': 'text/csv', 'X-Export-Truncated': '100' },
  }));
  show();
  await screen.findByText('Updated Morning');
  fireEvent.click(button('Export'));
  expect(await screen.findByRole('alert')).toHaveTextContent('Only the newest matching events');
  expect(get.mock.calls[1][0]).toBe('/api/audit.csv?q=');
  expect(save).toHaveBeenCalledTimes(1);
});
