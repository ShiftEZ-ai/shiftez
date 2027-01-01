import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { CAPABILITY, ROLE_LABELS } from '../../contracts/types';
import * as api from '../../core/api/client';
import { queryClient } from '../../core/query/client';
import { resolveRoute } from '../../routes/manifest';
import { configureApi } from '../../core/api/client';
import { listRecords, refusalFields, saveRecord } from './api';
import {
  CONFIG_KINDS,
  descriptorForPath,
  mergeDescriptors,
} from './descriptors';

const verify = vi.hoisted(() => vi.fn());
vi.mock('../../core/api/client', async (original) => ({
  ...await original<typeof api>(), requireSession: verify,
}));

describe('Lane 2 descriptor-driven configuration', () => {
  beforeEach(() => {
    configureApi({ baseUrl: '' });
    vi.restoreAllMocks();
  });

  it('keeps the complete canonical catalogue and resolves display addresses', () => {
    expect(CONFIG_KINDS).toHaveLength(49);
    expect(descriptorForPath('/configuration/plan-and-billing')?.kind).toBe(
      'billing',
    );
    expect(descriptorForPath('/configuration/times-of-day')?.kind).toBe(
      'times_of_day',
    );
  });

  it('merges contract fields over safe fallback metadata without dropping unknown kinds', () => {
    const merged = mergeDescriptors({
      configuration: [
        {
          kind: 'locations',
          label: 'Sites',
          fields: [
            { name: 'code', label: 'Code', required: true, type: 'text' },
          ],
        },
      ],
    });
    expect(merged.locations.label).toBe('Sites');
    expect(merged.locations.fields).toEqual([
      { name: 'code', label: 'Code', required: true, type: 'text' },
    ]);
    expect(merged.people.label).toBe('People');
  });

  it('reads a catalogue through the shared API endpoint and unwraps its kind', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(
        JSON.stringify({ locations: [{ id: 'loc-1', name: 'Clinic' }] }),
        { status: 200 },
      ),
    );
    await expect(listRecords('locations')).resolves.toEqual([
      { id: 'loc-1', name: 'Clinic' },
    ]);
    const init = vi.mocked(globalThis.fetch).mock.calls[0]?.[1] as RequestInit;
    expect(String(vi.mocked(globalThis.fetch).mock.calls[0]?.[0])).toContain(
      '/api/catalogues?include=locations',
    );
    expect(new Headers(init.headers).get('X-Rota-Client')).toBe('web-v2');
  });

  it('maps structured server refusals into form and field messages', () => {
    expect(
      refusalFields({
        refusal: {
          message: 'Stale revision',
          fields: { name: 'Name changed' },
        },
      }),
    ).toEqual({ form: 'Stale revision', fields: { name: 'Name changed' } });
  });

  it('omits empty optional fields when creating a generated catalogue record', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), { status: 200 }),
    );
    await saveRecord('locations', {
      name: 'Synthetic room',
      starts_on: '2026-01-01',
      location_type_id: 'type-1',
      parent_id: '',
      ends_on: '',
    });
    const init = vi.mocked(globalThis.fetch).mock.calls[0]?.[1] as RequestInit;
    expect(JSON.parse(String(init.body)).payload.value).toEqual({
      name: 'Synthetic room',
      starts_on: '2026-01-01',
      location_type_id: 'type-1',
    });
  });
});

// @vitest-environment jsdom
import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from '@testing-library/react';
import { AccessPeople } from './access';
import { CollectionCatalogue, SettingsSection } from './configuration';
import { FALLBACK_DESCRIPTORS } from './descriptors';
import { Lane2Route } from './index';

function renderWithQuery(ui: ReactNode) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
}

function jsonResponse(body: unknown, status = 200) {
  return Promise.resolve(
    new Response(JSON.stringify(body), {
      status,
      headers: { 'Content-Type': 'application/json' },
    }),
  );
}

function laneFetch(
  body: {
    settings?: unknown;
    people?: unknown[];
    enabled?: boolean;
    locations?: unknown[];
    contracts?: unknown;
  } = {},
) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation((input, init) => {
    const url = String(input);
    if (url.includes('/api/contracts'))
      return jsonResponse(body.contracts ?? { configuration: [] });
    if (url.includes('/api/settings/') || url.includes('/api/department'))
      return jsonResponse(body.settings ?? { name: 'Loaded setting' });
    if (url.includes('/api/access'))
      return jsonResponse({ identities: body.people ?? [], accounts_enabled: body.enabled });
    if (url.includes('/api/catalogues?include=locations'))
      return jsonResponse({ locations: body.locations ?? [] });
    if (url.includes('/api/commands')) return jsonResponse({ ok: true });
    return jsonResponse({});
  });
}

describe('Lane 2 rendered behaviour', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    configureApi({ baseUrl: '' });
  });
  afterEach(() => cleanup());

  it('switches routes without violating the Rules of Hooks', async () => {
    laneFetch({ locations: [{ id: 'location-1', name: 'Clinic' }] });
    const session = {
      id: 'session',
      orgId: 'org',
      capabilities: ['catalogue.read', 'role.grant'], generation: 1,
    };
    const view = renderWithQuery(
      <Lane2Route path="/access/people" session={session} />,
    );
    await waitFor(() =>
      expect(
        screen.getByRole('heading', { name: 'People & roles' }),
      ).toBeInTheDocument(),
    );
    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <Lane2Route path="/configuration/locations" session={session} />
      </QueryClientProvider>,
    );
    await waitFor(() =>
      expect(
        screen.getByRole('heading', { name: 'Locations' }),
      ).toBeInTheDocument(),
    );
    expect(
      screen.queryByText(/Rendered fewer hooks|Rendered more hooks/),
    ).not.toBeInTheDocument();
  });

  it('loads settings, saves with an idempotency header, and renders refusal fields', async () => {
    const fetchMock = laneFetch({ settings: { name: 'Existing name' } });
    const descriptor = {
      ...FALLBACK_DESCRIPTORS.department,
      fields: [{ name: 'name', label: 'Name', required: true }],
    };
    const session = {
      id: 'session',
      orgId: 'org',
      capabilities: ['catalogue.department'],
    };
    renderWithQuery(
      <SettingsSection descriptor={descriptor} session={session} />,
    );
    const input = await screen.findByDisplayValue('Existing name');
    fireEvent.change(input, { target: { value: 'Updated name' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([url]) =>
          String(url).includes('/api/commands'),
        ),
      ).toBe(true),
    );
    const commandCall = fetchMock.mock.calls.find(([url]) =>
      String(url).includes('/api/commands'),
    );
    expect(
      new Headers(commandCall?.[1]?.headers).get('Idempotency-Key'),
    ).toBeTruthy();

    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.includes('/api/settings/'))
        return jsonResponse({ name: 'Existing name' });
      if (url.includes('/api/commands'))
        return jsonResponse(
          {
            error: {
              message: 'Invalid name',
              fields: { name: 'Name is invalid' },
            },
          },
          422,
        );
      return jsonResponse({});
    });
    fireEvent.change(await screen.findByDisplayValue('Updated name'), {
      target: { value: '!' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(
      await screen.findByText(/name: Name is invalid/),
    ).toBeInTheDocument();
  });

  it('opens a catalogue record with its existing values and saves updates', async () => {
    const fetchMock = laneFetch({
      locations: [
        {
          id: 'location-1',
          revision: 3,
          created_at: '2026-01-01T00:00:00Z',
          department_id: 'department-1',
          code: 'LOC-1',
          name: 'Clinic',
          description: 'Read-only projection text',
          starts_on: '2026-01-01',
          location_type_id: 'location-type-1',
        },
      ],
    });
    const descriptor = {
      ...FALLBACK_DESCRIPTORS.locations,
      fields: [{ name: 'name', label: 'Name', required: true }],
    };
    const session = {
      id: 'session',
      orgId: 'org',
      capabilities: ['catalogue.read', 'catalogue.create', 'catalogue.update'],
    };
    renderWithQuery(
      <CollectionCatalogue descriptor={descriptor} session={session} />,
    );
    fireEvent.click(await screen.findByRole('button', { name: 'Open' }));
    const input = await screen.findByDisplayValue('Clinic');
    expect(input).toHaveValue('Clinic');
    fireEvent.change(input, { target: { value: 'Main clinic' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([url]) =>
          String(url).includes('/api/commands'),
        ),
      ).toBe(true),
    );
    const commandCall = fetchMock.mock.calls.find(([url]) =>
      String(url).includes('/api/commands'),
    );
    expect(JSON.parse(String(commandCall?.[1]?.body)).kind).toBe(
      'catalogue.update',
    );
    expect(JSON.parse(String(commandCall?.[1]?.body)).target_id).toBe(
      'location-1',
    );
    expect(JSON.parse(String(commandCall?.[1]?.body)).expected_revision).toBe(3);
    expect(JSON.parse(String(commandCall?.[1]?.body)).payload.value).toMatchObject(
      {
        starts_on: '2026-01-01',
        location_type_id: 'location-type-1',
      },
    );
    expect(JSON.parse(String(commandCall?.[1]?.body)).payload.value).not.toEqual(
      expect.objectContaining({
        id: 'location-1',
        revision: 3,
        created_at: '2026-01-01T00:00:00Z',
        department_id: 'department-1',
        code: 'LOC-1',
        description: 'Read-only projection text',
      }),
    );
  });

  it('filters access search results and gates actions with canonical permissions', async () => {
    laneFetch({
      enabled: true,
      people: [
        { id: '1', display_name: 'Alpha', disabled: true, subject: 'Beta' },
        { id: '2', display_name: 'Beta', disabled: false },
      ],
    });
    renderWithQuery(
      <AccessPeople
        session={{ id: 'session', orgId: 'org', generation: 1, capabilities: ['access.system_roles'] }}
      />,
    );
    await screen.findByText('Alpha');
    fireEvent.change(
      screen.getByRole('textbox', { name: 'Search People & roles' }),
      { target: { value: 'Beta' } },
    );
    await waitFor(() => {
      expect(screen.queryByText('Alpha')).not.toBeInTheDocument();
      expect(screen.getByText('Beta')).toBeInTheDocument();
    });
    expect(screen.queryByRole('button', { name: 'Invite person' })).toBeNull();
    expect(screen.getByText('Enabled')).toBeVisible();
  });
});

describe('People & roles invitations', () => {
  const dept = { id: 'user', orgId: 'org', deptId: 'dept', generation: 7, capabilities: ['role.grant'] };
  const session = { ...dept, capabilities: [...dept.capabilities, 'access.installation_admin'] };
  const billing = CAPABILITY['ui.billing'][0];
  const link = location.origin + '/invite/synthetic_test';
  const button = (name: string) => screen.getByRole('button', { name });
  const directory = { enabled: true, people: [{ id: '1', display_name: 'Alpha', disabled: false }] };

  beforeEach(() => {
    verify.mockReset();
    laneFetch(directory);
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); });

  async function form(actor = session) {
    const view = renderWithQuery(<AccessPeople session={actor} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Invite person' }));
    return view;
  }

  function fill() {
    for (const [name, value] of Object.entries({ 'Display name': 'Contact', 'Sign-in name': 'contact',
      Email: 'contact@example.test', Reason: 'Manage invoices' })) fireEvent.change(screen.getByLabelText(name), { target: { value } });
  }

  it('gates reads independently from granting roles and from billing', () => {
    for (const capability of ['role.grant', 'access.installation_admin', 'access.system_roles']) {
      const context = { phone: false, capabilities: [capability] };
      expect(resolveRoute('/access/people', context).refusal).toBeUndefined();
      expect(resolveRoute('/access/people', { ...context, phone: true }).refusal?.kind).toBe('desktop');
      expect(resolveRoute('/configuration/billing', context).refusal?.kind).toBe('restricted');
    }
    expect(resolveRoute('/access/people', { phone: false, capabilities: ['billing.manage'] }).refusal?.kind).toBe('restricted');
    render(<AccessPeople session={{ ...session, phone: true }} />);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('blocks reads for non-managers, and writes for a sole installation manager', async () => {
    const view = render(<AccessPeople session={{ ...session, capabilities: ['billing.manage'] }} />);
    expect(globalThis.fetch).not.toHaveBeenCalled();
    view.rerender(<AccessPeople session={{ ...session, capabilities: ['access.installation_admin'] }} />);
    await screen.findByText('Alpha');
    expect(screen.queryByText('Invite person')).toBeNull();
  });

  it('requires an authenticated generation even with admin authority', async () => {
    render(<AccessPeople session={{ ...dept, generation: undefined }} />);
    await screen.findByRole('alert');
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });

  it('keeps managed accounts off unless explicitly enabled and blocks support writes', async () => {
    vi.mocked(globalThis.fetch).mockImplementationOnce(() => jsonResponse({ identities: [] }));
    const view = render(<AccessPeople session={session} />);
    await screen.findByText(/Invitations are disabled/);
    expect(screen.queryByText('Invite person')).toBeNull();
    view.rerender(<AccessPeople session={{ ...session, supportMode: true }} />);
    await screen.findByText('Alpha');
    expect(screen.queryByText('Invite person')).toBeNull();
  });

  it('limits department admins to their grantable roles and allows no role', async () => {
    await form(dept);
    expect(screen.getByRole('option', { name: ROLE_LABELS[CAPABILITY['ui.staff'][0]] })).toBeVisible();
    expect(screen.queryByRole('option', { name: ROLE_LABELS[billing] })).toBeNull();
    expect(screen.queryByRole('option', { name: ROLE_LABELS[CAPABILITY['ui.operator'][0]] })).toBeNull();
    fireEvent.click(button('Create invitation'));
    expect(screen.getByLabelText('Display name')).toHaveFocus();
    expect(screen.getByLabelText('Access role')).toHaveValue('');
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });

  it('invites without protected roles and keeps the single-use link out of caches', async () => {
    const send = vi.spyOn(api, 'command').mockResolvedValue({ one_time_link: link });
    await form();
    expect(screen.queryByRole('option', { name: ROLE_LABELS[billing] })).toBeNull();
    fill();
    fireEvent.click(button('Create invitation'));
    expect(await screen.findByLabelText('One-time link')).toHaveValue(link);
    expect(send).toHaveBeenCalledWith('/api/commands', {
      kind: 'account.invite',
      payload: { display_name: 'Contact', username: 'contact', email: 'contact@example.test',
        reason: 'Manage invoices', roles: [] },
    }, [], undefined, { generation: 7, receipts: false });
    expect(queryClient.getMutationCache().getAll()).toHaveLength(0);
    expect(JSON.stringify([queryClient.getQueriesData({}), window.sessionStorage, window.localStorage])).not.toContain(link);
    fireEvent.click(button('Done'));
    expect(screen.queryByLabelText('One-time link')).toBeNull();
    await screen.findByText('Alpha');
    expect(globalThis.fetch).toHaveBeenCalledTimes(2);
  });

  it('keeps direct protected invites available to an authorised operator', async () => {
    const send = vi.spyOn(api, 'command').mockResolvedValue({ one_time_link: link });
    await form({ ...session, capabilities: [...session.capabilities, 'access.system_roles'] });
    fill();
    fireEvent.change(screen.getByLabelText('Access role'), { target: { value: billing } });
    fireEvent.click(button('Create invitation'));
    await screen.findByLabelText('One-time link');
    expect(send.mock.calls[0][1]).toMatchObject({ payload: { roles: [billing] } });
  });

  const account = { username: 'who.accepted', email: 'hidden@example.test', accepted_at: '2026-01-01T00:00:00Z' };
  const accepted = { identities: directory.people, accounts_enabled: true, bindings: [], accounts: { '1': account } };
  const pending = { ...accepted, accounts: { '1': { ...account, invite_open: true, accepted_at: null } } };
  const read = (body: unknown) => vi.mocked(globalThis.fetch).mockImplementationOnce(() => jsonResponse(body));

  function confirmGrant(fresh: unknown) {
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: 'Manage invoices' } });
    fireEvent.change(screen.getByLabelText('Access role'), { target: { value: billing } });
    read(fresh);
    read({ today: '2027-02-03' });
    fireEvent.click(button('Confirm grant'));
  }

  it('requires an accepted account, an explicit grant and a reason', async () => {
    const send = vi.spyOn(api, 'command').mockResolvedValue({});
    read(pending);
    render(<AccessPeople session={session} />);
    await screen.findByText('Pending acceptance');
    expect(screen.queryByText('Give a role')).toBeNull();
    read(accepted);
    fireEvent.click(button('Refresh'));
    fireEvent.click(await screen.findByText('Give a role'));
    expect(screen.getByText(account.username)).toBeVisible();
    expect(document.body).not.toHaveTextContent(account.email);
    fireEvent.click(button('Confirm grant'));
    expect(screen.getByLabelText('Reason')).toHaveFocus();
    expect(screen.getByText('Choose a role.')).toBeVisible();
    expect(send).not.toHaveBeenCalled();
    confirmGrant(accepted);
    read({ ...accepted, bindings: [{ identity_id: '1', role: billing, history_state: 'current' }] });
    fireEvent.submit(screen.getByRole('form', { name: 'Give a role' }));
    await screen.findByText('Accepted · ' + ROLE_LABELS[billing]);
    expect(screen.queryByText('Give a role')).toBeNull();
    expect(send).toHaveBeenCalledTimes(1);
    expect(send).toHaveBeenCalledWith('/api/commands', { kind: 'role.grant', payload: {
      identity_id: '1', role: billing, reason: 'Manage invoices', starts_on: '2027-02-03',
    } }, [], undefined, { generation: 7, receipts: false });
  });

  it.each([
    ['pending', pending], ['renamed', { ...accepted, accounts: { '1': { ...account, username: 'another' } } }],
    ['already bound', { ...accepted, bindings: [{ identity_id: '1' }] }],
    ['replaced', { ...accepted, identities: [{ ...directory.people[0], id: '2' }], accounts: { '2': account } }],
    ['session changed', accepted],
  ])('does not grant after refresh when %s', async (state, fresh) => {
    const send = vi.spyOn(api, 'command');
    read(accepted);
    render(<AccessPeople session={session} />);
    fireEvent.click(await screen.findByText('Give a role'));
    confirmGrant(fresh);
    if (state === 'session changed') verify.mockImplementation(() => { throw new Error('Changed'); });
    await screen.findByRole('alert');
    expect(send).not.toHaveBeenCalled();
  });

  it('clears a displayed link when another tab changes the session', async () => {
    vi.spyOn(api, 'command').mockResolvedValue({ one_time_link: link });
    await form();
    fill();
    fireEvent.click(button('Create invitation'));
    await screen.findByLabelText('One-time link');
    verify.mockImplementation(() => { throw new Error('Changed'); });
    fireEvent.focus(window);
    expect(await screen.findByRole('alert')).toHaveTextContent('Access changed');
    expect(screen.queryByLabelText('One-time link')).toBeNull();
  });

  it('discards an open link and directory on a change of tenant', async () => {
    vi.spyOn(api, 'command').mockResolvedValue({ one_time_link: link });
    const view = await form();
    fill();
    fireEvent.click(button('Create invitation'));
    await screen.findByLabelText('One-time link');
    view.rerender(<AccessPeople session={{ ...session, orgId: 'other', generation: 8, capabilities: [] }} />);
    expect(screen.queryByLabelText('One-time link')).toBeNull();
    expect(screen.queryByText('Alpha')).toBeNull();
  });

  it('does not send from a stale session', async () => {
    const send = vi.spyOn(api, 'command');
    await form();
    fill();
    verify.mockImplementation(() => { throw new Error('Changed'); });
    fireEvent.click(button('Create invitation'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Access changed');
    expect(screen.queryByLabelText('Email')).toBeNull();
    expect(send).not.toHaveBeenCalled();
  });

  it('refuses late links, including duplicate submits while pending', async () => {
    let finish!: (value: unknown) => void;
    const send = vi.spyOn(api, 'command').mockReturnValue(new Promise(resolve => { finish = resolve; }));
    await form();
    fill();
    fireEvent.click(button('Create invitation'));
    expect(button('Creating…')).toBeDisabled();
    fireEvent.submit(screen.getByRole('form', { name: 'Invite person' }));
    verify.mockImplementation(() => { throw new Error('Changed'); });
    finish({ one_time_link: link });
    await screen.findByRole('alert');
    expect(send).toHaveBeenCalledTimes(1);
    expect(screen.queryByLabelText('One-time link')).toBeNull();
  });

  it.each([403, 503, 200])('clears the form without retries after HTTP %i and no link', async status => {
    const send = vi.spyOn(api, 'command');
    if (status === 200) send.mockResolvedValue({ link: { purpose: 'invite' } });
    else send.mockRejectedValue(new api.ApiError(status, { code: 'REFUSED', message: 'Refused' }));
    await form();
    fill();
    fireEvent.click(button('Create invitation'));
    expect(await screen.findByRole('alert')).toHaveTextContent(status === 403 ? 'Access changed' : 'not confirmed');
    expect(screen.queryByLabelText('Email')).toBeNull();
    expect(screen.queryByText('Create invitation')).toBeNull();
    expect(send).toHaveBeenCalledTimes(1);
  });

  it('rejects invalid input using the invite contract without sending', async () => {
    const send = vi.spyOn(api, 'command');
    await form();
    fill();
    fireEvent.change(screen.getByLabelText('Sign-in name'), { target: { value: 'Bad User' } });
    fireEvent.change(screen.getByLabelText('Reason'), { target: { value: ' ab ' } });
    fireEvent.click(button('Create invitation'));
    expect(screen.getByLabelText('Sign-in name')).toHaveFocus();
    expect(screen.getByLabelText('Reason')).toHaveAccessibleDescription('Enter at least 3 characters.');
    expect(send).not.toHaveBeenCalled();
  });

  it('keeps definite validation refusals editable', async () => {
    vi.spyOn(api, 'command').mockRejectedValue(new api.ApiError(422, {
      code: 'SCHEMA_INVALID', message: 'Check the email', fields: { email: 'Use a work address' },
    }));
    await form();
    fill();
    fireEvent.click(button('Create invitation'));
    expect(await screen.findByRole('alert')).toHaveTextContent('Check the email');
    expect(screen.getByLabelText('Email')).toHaveAccessibleDescription('Use a work address');
    expect(screen.getByLabelText('Email')).toHaveFocus();
    expect(button('Create invitation')).toBeEnabled();
  });
});
