import { useQuery } from '@tanstack/react-query';
import { request } from '../../core/api/client';
import { scopedKey } from '../../core/query/client';
import { customerBilling, systemPlans } from '../../routes/manifest';
import { COLLECTION_DESCRIPTORS } from '../../contracts/descriptors';

export type ConfigField = {
  name: string;
  label: string;
  required?: boolean;
  type?: 'text' | 'number' | 'date';
};
export type ConfigDescriptor = {
  kind: string;
  label: string;
  singular: string;
  group: string;
  settings: boolean;
  address: string;
  purpose?: string;
  fields: ConfigField[];
  capabilities: { read: string; write: string };
};

/** The canonical 49 configuration kinds. Addresses are kept here so route names never leak into API kinds. */
export const CONFIG_KINDS = [
  'setup',
  'assignment_types',
  'recurring_series',
  'times_of_day',
  'operating_calendars',
  'date_sets',
  'locations',
  'location_types',
  'closures',
  'services',
  'resource_pools',
  'categories',
  'capabilities',
  'scheduling_groups',
  'leave_types',
  'contact_types',
  'names',
  'tags',
  'auto_schedule',
  'swaps',
  'changes',
  'department_content',
  'events',
  'event_types',
  'notifications',
  'email',
  'reminders',
  'organisation',
  'department',
  'branding',
  'display',
  'billing',
  'billing_plans',
  'sign_in',
  'sign_in_sessions',
  'integrations',
  'ai',
  'connected_agents',
  'ai_provider',
  'programmes',
  'programme_memberships',
  'mentorships',
  'cohorts',
  'rotation_types',
  'rotations',
  'programme_calendar_entries',
  'rotation_templates',
  'board',
  'people',
] as const;
export type ConfigKind = (typeof CONFIG_KINDS)[number];

type Meta = {
  label: string;
  singular?: string;
  group: string;
  address?: string;
  settings?: boolean;
  purpose?: string;
};
const metadata: Record<ConfigKind, Meta> = {
  setup: { label: 'Setup guide', group: 'Start' },
  assignment_types: {
    label: 'Duty types',
    singular: 'duty type',
    group: 'Duties & hours',
  },
  recurring_series: {
    label: 'Recurring sessions',
    singular: 'recurring session',
    group: 'Duties & hours',
  },
  times_of_day: {
    label: 'Times of day',
    group: 'Duties & hours',
    settings: true,
    address: 'times-of-day',
  },
  operating_calendars: {
    label: 'Opening hours',
    singular: 'opening hours',
    group: 'Duties & hours',
    address: 'opening-hours',
  },
  date_sets: {
    label: 'Holidays & dates off',
    singular: 'date set',
    group: 'Duties & hours',
    address: 'holidays',
  },
  locations: {
    label: 'Locations',
    singular: 'location',
    group: 'Places & services',
  },
  location_types: {
    label: 'Location types',
    singular: 'location type',
    group: 'Places & services',
  },
  closures: {
    label: 'Closures',
    singular: 'closure',
    group: 'Places & services',
    settings: true,
  },
  services: {
    label: 'Services',
    singular: 'service',
    group: 'Places & services',
  },
  resource_pools: {
    label: 'Resource pools',
    singular: 'resource pool',
    group: 'Places & services',
  },
  categories: { label: 'Ranks', singular: 'rank', group: 'People' },
  capabilities: {
    label: 'Skills & capabilities',
    singular: 'skill',
    group: 'People',
  },
  scheduling_groups: {
    label: 'Scheduling groups',
    singular: 'scheduling group',
    group: 'People',
    settings: true,
    address: 'scheduling-groups',
  },
  leave_types: {
    label: 'Leave types',
    singular: 'leave type',
    group: 'People',
  },
  contact_types: {
    label: 'Contact types',
    singular: 'contact type',
    group: 'People',
  },
  names: { label: 'Names & codes', group: 'People', settings: true },
  tags: { label: 'Tags', singular: 'tag', group: 'People' },
  auto_schedule: {
    label: 'Auto-schedule & scoring',
    group: 'Planning',
    settings: true,
  },
  swaps: { label: 'Swaps', group: 'Planning', settings: true },
  changes: {
    label: 'Approvals & bulk changes',
    group: 'Planning',
    settings: true,
    address: 'approvals-and-bulk-changes',
  },
  department_content: {
    label: 'Announcements',
    singular: 'announcement',
    group: 'Messages & alerts',
    address: 'announcements',
  },
  events: {
    label: 'Events',
    singular: 'event',
    group: 'Messages & alerts',
    settings: true,
  },
  event_types: {
    label: 'Event types',
    singular: 'event type',
    group: 'Messages & alerts',
    address: 'event-types',
  },
  notifications: {
    label: 'Notifications',
    group: 'Messages & alerts',
    settings: true,
  },
  email: { label: 'Email', group: 'Messages & alerts', settings: true },
  reminders: {
    label: 'Reminders & alerts',
    group: 'Messages & alerts',
    settings: true,
  },
  organisation: {
    label: 'Organisation details',
    group: 'Organisation',
    settings: true,
  },
  department: {
    label: 'Department details',
    group: 'Organisation',
    settings: true,
  },
  branding: {
    label: 'Name and logo',
    group: 'Organisation',
    settings: true,
    address: 'name-and-logo',
  },
  display: {
    label: 'Page display',
    group: 'Organisation',
    settings: true,
    address: 'page-display',
  },
  billing: {
    label: customerBilling.label,
    group: 'Organisation',
    settings: true,
    address: 'plan-and-billing',
  },
  billing_plans: {
    label: systemPlans.label,
    group: 'Organisation',
    settings: true,
    address: 'plans',
  },
  sign_in: { label: 'Sign-in', group: 'Access & connections', settings: true },
  sign_in_sessions: {
    label: 'Sign-in sessions',
    group: 'Access & connections',
    settings: true,
    address: 'sign-in-sessions',
  },
  integrations: {
    label: 'Integrations',
    group: 'Access & connections',
    settings: true,
  },
  ai: {
    label: 'AI & agents',
    group: 'Access & connections',
    settings: true,
    address: 'ai-and-agents',
  },
  connected_agents: {
    label: 'Connected agents',
    singular: 'connected agent',
    group: 'Access & connections',
    settings: true,
    address: 'connected-agents',
  },
  ai_provider: {
    label: 'AI provider',
    group: 'Access & connections',
    settings: true,
    address: 'ai-provider',
  },
  programmes: {
    label: 'Programmes',
    singular: 'programme',
    group: 'Programmes',
  },
  programme_memberships: {
    label: 'Programme memberships',
    singular: 'programme membership',
    group: 'Programmes',
  },
  mentorships: {
    label: 'Attachments',
    singular: 'attachment',
    group: 'Programmes',
  },
  cohorts: { label: 'Cohorts', singular: 'cohort', group: 'Programmes' },
  rotation_types: {
    label: 'Rotation types',
    singular: 'rotation type',
    group: 'Programmes',
  },
  rotations: { label: 'Rotations', singular: 'rotation', group: 'Programmes' },
  programme_calendar_entries: {
    label: 'Academic calendar',
    singular: 'academic calendar entry',
    group: 'Programmes',
  },
  rotation_templates: {
    label: 'Rotation templates',
    singular: 'rotation template',
    group: 'Programmes',
  },
  board: { label: 'Rotation board', group: 'Programmes', settings: true },
  people: { label: 'People', singular: 'person', group: 'People' },
};
const defaultFields: ConfigField[] = [
  { name: 'name', label: 'Name', required: true },
  { name: 'description', label: 'Description' },
];

function generatedFields(kind: ConfigKind): ConfigField[] {
  const descriptor = (COLLECTION_DESCRIPTORS as Record<string, unknown>)[kind];
  if (!descriptor || typeof descriptor !== 'object') return [];
  const actions = (descriptor as Record<string, unknown>).actions;
  const edit = actions && typeof actions === 'object'
    ? (actions as Record<string, unknown>).edit
    : undefined;
  const fields = edit && typeof edit === 'object'
    ? (edit as Record<string, unknown>).fields
    : undefined;
  if (!fields || typeof fields !== 'object') return [];
  return Object.entries(fields).flatMap(([name, value]) => {
    if (!value || typeof value !== 'object') return [];
    const field = value as Record<string, unknown>;
    const schema = field.schema && typeof field.schema === 'object'
      ? field.schema as Record<string, unknown>
      : {};
    const type = schema.format === 'date'
      ? 'date'
      : schema.type === 'integer' || schema.type === 'number'
        ? 'number'
        : 'text';
    return [{
      name,
      label: typeof field.label === 'string' ? field.label : name,
      required: field.required === true,
      type: type as ConfigField['type'],
    }];
  });
}
const settingPermissions: Partial<Record<ConfigKind, string>> = {
  times_of_day: 'catalogue.department',
  closures: 'catalogue.department',
  scheduling_groups: 'catalogue.department',
  auto_schedule: 'planning.configure',
  swaps: 'catalogue.department',
  changes: 'department.bulk_settings',
  events: 'catalogue.department',
  notifications: 'notification.policy.update',
  email: 'email.settings',
  reminders: 'catalogue.department',
  organisation: 'catalogue.department',
  department: 'catalogue.department',
  branding: 'branding.configure',
  display: 'catalogue.department',
  sign_in: 'access.installation_admin',
  sign_in_sessions: 'access.installation_admin',
  integrations: 'integrations.github',
  ai: 'ai.providers',
  connected_agents: 'ai.providers',
  ai_provider: 'ai.providers',
  board: 'planning.configure',
};

const descriptorFor = (kind: ConfigKind): ConfigDescriptor => {
  const item = metadata[kind];
  const billing = kind === 'billing' ? customerBilling : kind === 'billing_plans' ? systemPlans : undefined;
  const settingPermission = billing?.capability ?? settingPermissions[kind];
  const fields = generatedFields(kind);
  return {
    kind,
    label: item.label,
    singular: item.singular ?? 'record',
    group: item.group,
    settings: !!item.settings,
    address: item.address ?? kind,
    purpose: item.purpose,
    fields: fields.length ? fields : defaultFields,
    capabilities: {
      read: billing?.capability ?? 'catalogue.read',
      write: settingPermission ?? 'catalogue.update',
    },
  };
};
export const FALLBACK_DESCRIPTORS: Record<string, ConfigDescriptor> =
  Object.fromEntries(CONFIG_KINDS.map((kind) => [kind, descriptorFor(kind)]));
export const COLLECTION_KINDS = [
  'assignment_types',
  'recurring_series',
  'operating_calendars',
  'date_sets',
  'locations',
  'location_types',
  'services',
  'resource_pools',
  'categories',
  'capabilities',
  'leave_types',
  'contact_types',
  'department_content',
  'event_types',
] as const;
export const ACCESS_PATHS = [
  '/access/people',
  '/access/routes',
  '/access/history',
  '/access/support',
] as const;
export const SYSTEM_PATHS = [
  '/system/imports',
  '/system/operations',
  '/system/delivery',
  '/system/audit',
  '/system/feedback',
] as const;
export const CONSOLE_PATHS = ['/console/organisations'] as const;

function fromContract(value: unknown): ConfigDescriptor[] {
  if (!value || typeof value !== 'object') return [];
  const source = value as Record<string, unknown>;
  const raw = source.configuration ?? source.config_kinds ?? source.descriptors;
  if (!Array.isArray(raw)) return [];
  return raw.flatMap((item) => {
    if (!item || typeof item !== 'object') return [];
    const row = item as Record<string, unknown>;
    const kind =
      typeof row.kind === 'string'
        ? row.kind
        : typeof row.key === 'string'
          ? row.key
          : '';
    if (!kind || !FALLBACK_DESCRIPTORS[kind]) return [];
    const fallback = FALLBACK_DESCRIPTORS[kind];
    const fields = Array.isArray(row.fields)
      ? row.fields.flatMap((field) => {
          if (
            !field ||
            typeof field !== 'object' ||
            typeof (field as Record<string, unknown>).name !== 'string'
          )
            return [];
          const item = field as Record<string, unknown>;
          return [
            {
              name: item.name as string,
              label:
                typeof item.label === 'string'
                  ? item.label
                  : (item.name as string),
              required: item.required === true,
              type: (item.type === 'number' || item.type === 'date'
                ? item.type
                : 'text') as ConfigField['type'],
            },
          ];
        })
      : [];
    const capabilities =
      row.capabilities && typeof row.capabilities === 'object'
        ? {
            ...fallback.capabilities,
            ...(row.capabilities as Partial<ConfigDescriptor['capabilities']>),
          }
        : fallback.capabilities;
    return [
      {
        ...fallback,
        label: typeof row.label === 'string' ? row.label : fallback.label,
        fields: fields.length ? fields : fallback.fields,
        capabilities,
      },
    ];
  });
}
export function mergeDescriptors(
  contract: unknown,
): Record<string, ConfigDescriptor> {
  return {
    ...FALLBACK_DESCRIPTORS,
    ...Object.fromEntries(
      fromContract(contract).map((descriptor) => [descriptor.kind, descriptor]),
    ),
  };
}
export function descriptorForPath(path: string): ConfigDescriptor | undefined {
  const section = path.replace(/^\/configuration\//, '').replace(/\/$/, '');
  return Object.values(FALLBACK_DESCRIPTORS).find(
    (item) => item.address === section || item.kind === section,
  );
}
export function useConfigDescriptors(orgId?: string, deptId?: string) {
  return useQuery({
    queryKey: scopedKey(orgId, deptId, 'configuration-descriptors'),
    queryFn: async () => mergeDescriptors(await request('/api/contracts')),
    staleTime: 5 * 60_000,
  });
}
