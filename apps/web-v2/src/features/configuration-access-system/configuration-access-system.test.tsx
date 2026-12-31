import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { configureApi } from '../../core/api/client';
import { listRecords, refusalFields, saveRecord } from './api';
import {
  CONFIG_KINDS,
  descriptorForPath,
  mergeDescriptors,
} from './descriptors';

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
      return jsonResponse({ identities: body.people ?? [] });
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
      capabilities: ['catalogue.read'],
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
      people: [
        { id: '1', name: 'Alpha' },
        { id: '2', name: 'Beta' },
      ],
    });
    renderWithQuery(
      <AccessPeople
        session={{ id: 'session', orgId: 'org', capabilities: [] }}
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
    expect(
      screen.getByRole('button', { name: 'Invite / link' }),
    ).toBeDisabled();
    expect(
      screen.getByText('You do not have permission to grant roles'),
    ).toBeInTheDocument();
  });
});
