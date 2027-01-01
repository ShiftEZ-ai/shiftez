import {
  command as sendCommand,
  request,
  type ApiError,
} from '../../core/api/client';

export type Row = Record<string, unknown> & { id?: string; revision?: number };
export type RefusalFields = { form?: string; fields: Record<string, string> };

export function refusalFields(error: unknown): RefusalFields {
  const refusal = (error as ApiError)?.refusal;
  return {
    form: refusal?.message,
    fields: refusal?.fields ?? {},
  };
}

const responseRows = (result: unknown, kind: string): Row[] => {
  if (Array.isArray(result)) return result as Row[];
  if (!result || typeof result !== 'object') return [];

  const value =
    (result as Record<string, unknown>)[kind] ??
    (result as Record<string, unknown>).records ??
    (result as Record<string, unknown>).rows ??
    (result as Record<string, unknown>).batches ??
    (result as Record<string, unknown>).events ??
    (result as Record<string, unknown>).reports ??
    (result as Record<string, unknown>).operations;

  return Array.isArray(value) ? (value as Row[]) : [];
};

const specialReads: Record<string, string> = {
  people: '/api/access',
  'review-routes': '/api/review-routes',
  'role-history': '/api/access',
  'support-access': '/api/support-access',
  imports: '/api/staff-imports',
  operations: '/api/operations',
  delivery: '/api/system/status-files',
  audit: '/api/audit',
  feedback: '/api/feedback',
  'platform-organisations': '/api/platform/organisations',
};

const settingsReads: Record<string, string> = {
  organisation: '/api/organisation',
  department: '/api/department',
  display: '/api/department/display/versions',
  email: '/api/email/settings',
  billing: '/api/billing/settings',
  billing_plans: '/api/billing/plans',
  auto_schedule: '/api/planning-settings',
  changes: '/api/bulk/settings',
  notifications: '/api/admin/notifications/policy',
};

export async function listRecords(kind: string): Promise<Row[]> {
  const endpoint = specialReads[kind];
  const result = await request<unknown>(
    endpoint ?? `/api/catalogues?include=${encodeURIComponent(kind)}`,
  );

  if (
    kind === 'people' &&
    result &&
    typeof result === 'object' &&
    Array.isArray((result as Record<string, unknown>).identities)
  ) {
    return (result as Record<string, unknown>).identities as Row[];
  }

  return responseRows(result, kind);
}

export async function loadSettings(kind: string): Promise<Row> {
  const result = await request<unknown>(
    settingsReads[kind] ?? `/api/settings/${encodeURIComponent(kind)}`,
  );
  if (!result || typeof result !== 'object' || Array.isArray(result)) return {};

  const row = result as Record<string, unknown>;
  const nested = row.settings ?? row.value ?? row.data;
  return nested && typeof nested === 'object' && !Array.isArray(nested)
    ? (nested as Row)
    : (row as Row);
}

export async function saveRecord(
  kind: string,
  values: Row,
  id?: string,
  expectedRevision?: number,
) {
  const createValues = id
    ? values
    : Object.fromEntries(
        Object.entries(values).filter(([, value]) => value !== ''),
      );
  return sendCommand<
    {
      kind: string;
      target_id?: string;
      expected_revision?: number;
      payload: Row;
    },
    unknown
  >(
    '/api/commands',
    {
      kind: `catalogue.${id ? 'update' : 'create'}`,
      ...(id ? { target_id: id } : {}),
      ...(id && expectedRevision !== undefined
        ? { expected_revision: expectedRevision }
        : {}),
      payload: {
        catalogue: kind,
        value: createValues,
        reason: id
          ? 'Update configuration record'
          : 'Create configuration record',
      },
    },
    [],
  );
}

const settingCommands: Record<string, string> = {
  organisation: 'organisation.settings',
  department: 'department.settings',
  display: 'department.display',
  email: 'email.settings',
  billing: 'billing.settings.save',
  billing_plans: 'billing.settings.save',
  auto_schedule: 'planning.settings',
  swaps: 'swap.settings',
  changes: 'department.bulk_settings',
};

export async function saveSettings(kind: string, values: Row) {
  return sendCommand(
    '/api/commands',
    {
      kind: settingCommands[kind] ?? `configuration.${kind}.settings`,
      payload: values,
    },
    [],
  );
}

export async function removeRecord(kind: string, id: string) {
  return sendCommand(
    '/api/commands',
    {
      kind: 'catalogue.update',
      payload: {
        catalogue: kind,
        value: { id, active: false },
        reason: 'Archive configuration record',
      },
    },
    [],
  );
}

export function command(path: string, input: Row = {}) {
  return sendCommand(path, input, []);
}
