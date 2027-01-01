import { useEffect, useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { can, type Session } from '../../core/auth/session';
import { scopedKey } from '../../core/query/client';
import { pushToast } from '../../core/ui/toast';
import { Bdi, UnsavedGuard } from '../../ui/clinical';
import { Button, Input, StatusBadge, ToastTray } from '../../ui/primitives';
import { ExcelImport } from '../../ui/shared/ExcelImport';
import { CollectionPage } from '../../ui/shared/CollectionPage';
import { DataTable } from '../../ui/shared/DataTable';
import { DetailsPanel } from '../../ui/shared/RecordDetail';
import { RecordForm, type FieldSchema } from '../../ui/shared/RecordForm';
import {
  COLLECTION_KINDS,
  type ConfigDescriptor,
  type ConfigField,
  type ConfigDescriptor as Descriptor,
  useConfigDescriptors,
} from './descriptors';
import {
  loadSettings,
  listRecords,
  refusalFields,
  removeRecord,
  saveRecord,
  saveSettings,
  type Row,
} from './api';

const READ_ONLY_RECORD_FIELDS = new Set([
  'id',
  'revision',
  'created_at',
  'department_id',
  'code',
]);

function editableRecordValues(
  kind: string,
  selected: Row,
  values: Record<string, string>,
): Row {
  const merged = { ...selected, ...values };
  const omitted = new Set(READ_ONLY_RECORD_FIELDS);
  if (kind === 'locations') omitted.add('description');
  return Object.fromEntries(
    Object.entries(merged).filter(([key]) => !omitted.has(key)),
  );
}

function fieldToSchema(field: ConfigField, initial: Row = {}): FieldSchema {
  const value = initial[field.name];
  return {
    name: field.name,
    label: field.label,
    required: field.required,
    type: field.type,
    render: ({ name, id, errorId }) => (
      <input
        id={id}
        name={name}
        type={field.type ?? 'text'}
        required={field.required}
        defaultValue={value == null ? '' : String(value)}
        aria-describedby={errorId}
        className="h-11 w-full rounded-control border border-line bg-bg px-3"
      />
    ),
  };
}

function SaveBar({
  dirty,
  saving,
  onSave,
  onUndo,
}: {
  dirty: boolean;
  saving: boolean;
  onSave: () => void;
  onUndo: () => void;
}) {
  if (!dirty) return null;
  return (
    <div
      className="sticky bottom-2 z-20 mt-4 flex items-center justify-between gap-3 rounded-panel border border-line bg-surface p-3 shadow-lg"
      role="region"
      aria-label="Unsaved changes"
    >
      <span className="text-sm">Unsaved changes</span>
      <div className="flex gap-2">
        <Button
          variant="ghost"
          onClick={onUndo}
          disabled={saving}
          disabledWhy="Saving is in progress"
        >
          Undo
        </Button>
        <Button variant="primary" onClick={onSave} busy={saving}>
          Save changes
        </Button>
      </div>
    </div>
  );
}

export function SettingsSection({
  descriptor,
  session,
}: {
  descriptor: ConfigDescriptor;
  session?: Session;
}) {
  const queryKey = scopedKey(
    session?.orgId,
    session?.deptId,
    'configuration-settings',
    descriptor.kind,
  );
  const query = useQuery({
    queryKey,
    queryFn: () => loadSettings(descriptor.kind),
  });
  const [values, setValues] = useState<Row>({});
  const [saved, setSaved] = useState<Row>({});
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [notice, setNotice] = useState('');
  const [formVersion, setFormVersion] = useState(0);
  const writable = can(session, descriptor.capabilities.write);

  useEffect(() => {
    if (!query.data || dirty) return;
    setValues(query.data);
    setSaved(query.data);
    setFormVersion((version) => version + 1);
  }, [dirty, query.data]);

  const persist = async (next: Row): Promise<Record<string, string>> => {
    if (!writable)
      return { _form: 'You do not have permission to change this setting.' };
    setSaving(true);
    setErrors({});
    const previous = saved;
    try {
      await saveSettings(descriptor.kind, next);
      setValues(next);
      setSaved(next);
      setDirty(false);
      setNotice('Saved');
      setFormVersion((version) => version + 1);
      pushToast(`${descriptor.label} saved`, () => {
        void persist(previous);
      });
      return {};
    } catch (error) {
      const mapped = refusalFields(error);
      const mappedErrors = {
        ...mapped.fields,
        _form: mapped.form ?? 'Request refused',
      };
      setErrors(mappedErrors);
      return mappedErrors;
    } finally {
      setSaving(false);
    }
  };

  const submit = async (next: Record<string, string>) => {
    const normalized = next as Row;
    setValues(normalized);
    setDirty(true);
    return persist(normalized);
  };

  const undo = () => {
    setValues(saved);
    setDirty(false);
    setErrors({});
    setNotice('');
    setFormVersion((version) => version + 1);
  };

  return (
    <UnsavedGuard dirty={dirty}>
      <CollectionPage
        title={descriptor.label}
        actions={
          <>
            {descriptor.kind === 'board' && <ExcelImport area="rotations" dirty={dirty} />}
            <StatusBadge status={writable ? 'info' : 'neutral'}>
              {writable ? 'Editable' : 'Read only'}
            </StatusBadge>
          </>
        }
      >
        {query.isLoading ? <p role="status">Loading settings…</p> : null}
        {query.error ? (
          <p role="alert" className="text-err">
            Could not load settings.
          </p>
        ) : null}
        {!query.isLoading && !query.error ? (
          <div className="max-w-2xl rounded-panel border border-line bg-surface p-4">
            <RecordForm
              key={formVersion}
              fields={descriptor.fields.map((field) =>
                fieldToSchema(field, values),
              )}
              onSubmit={submit}
            />
            <div aria-live="polite" className="mt-2 text-sm text-err">
              {errors._form}
            </div>
            {Object.entries(errors)
              .filter(([key]) => key !== '_form')
              .map(([key, message]) => (
                <div key={key} className="text-sm text-err">
                  {key}: {message}
                </div>
              ))}
          </div>
        ) : null}
        <SaveBar
          dirty={dirty}
          saving={saving}
          onSave={() => void persist(values)}
          onUndo={undo}
        />
        {notice ? (
          <div role="status" className="mt-2 text-sm text-ok">
            {notice}
          </div>
        ) : null}
      </CollectionPage>
    </UnsavedGuard>
  );
}

export function CollectionCatalogue({
  descriptor,
  session,
}: {
  descriptor: Descriptor;
  session?: Session;
}) {
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<Row | null>(null);
  const [creating, setCreating] = useState(false);
  const [search, setSearch] = useState('');
  const queryKey = scopedKey(
    session?.orgId,
    session?.deptId,
    'configuration',
    descriptor.kind,
  );
  const query = useQuery({
    queryKey,
    queryFn: () => listRecords(descriptor.kind),
  });
  const locationTypes = useQuery({
    queryKey: scopedKey(session?.orgId, session?.deptId, 'configuration', 'location_types'),
    queryFn: () => listRecords('location_types'),
    enabled: false,
  });
  const rows = useMemo(
    () =>
      (query.data ?? []).filter(
        (row) =>
          !search ||
          Object.values(row).some((value) =>
            String(value ?? '')
              .toLowerCase()
              .includes(search.toLowerCase()),
          ),
      ),
    [query.data, search],
  );
  const columns = useMemo(
    () => [
      ...[...descriptor.fields]
        .sort((a, b) => Number(b.name === 'name') - Number(a.name === 'name'))
        .slice(0, 5)
        .map((field) => ({
        accessorKey: field.name,
        header: field.label,
        cell: ({ getValue }: { getValue: () => unknown }) => (
          <Bdi>{String(getValue() ?? '—')}</Bdi>
        ),
        })),
      {
        id: 'actions',
        header: 'Actions',
        cell: ({ row }: { row: { original: Row } }) => (
          <Button
            variant="secondary"
            onClick={() => {
              setCreating(false);
              setSelected(row.original);
            }}
          >
            Open
          </Button>
        ),
      },
    ],
    [descriptor.fields],
  );
  const canCreate = can(session, 'catalogue.create');
  const writable = can(session, descriptor.capabilities.write);
  const close = () => {
    setSelected(null);
    setCreating(false);
  };
  const save = async (values: Record<string, string>) => {
    await saveRecord(
      descriptor.kind,
      selected
        ? editableRecordValues(descriptor.kind, selected, values)
        : values,
      selected?.id,
      selected?.revision,
    );
    await queryClient.invalidateQueries({ queryKey });
    close();
    pushToast(`${descriptor.singular} saved`);
  };
  const openCreate = () => {
    setSelected(null);
    if (descriptor.kind === 'locations' && !locationTypes.data) {
      void locationTypes.refetch().finally(() => setCreating(true));
      return;
    }
    setCreating(true);
  };
  const remove = async () => {
    if (!selected?.id) return;
    await removeRecord(descriptor.kind, selected.id);
    await queryClient.invalidateQueries({ queryKey });
    close();
    pushToast(`${descriptor.singular} archived`);
  };
  const formValues = selected ?? (
    creating && descriptor.kind === 'locations'
      ? {
          starts_on: new Date().toISOString().slice(0, 10),
          location_type_id: locationTypes.data?.find((row) => row.id)?.id ?? '',
        }
      : {}
  );
  const formKey = selected?.id ?? (
    creating ? `new-${String(formValues.location_type_id ?? '')}` : 'new'
  );

  return (
    <CollectionPage
      title={descriptor.label}
      search={
        <Input
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          placeholder="Search records"
          aria-label="Search records"
        />
      }
      actions={
        <>
          {descriptor.kind === 'rotations' && <ExcelImport area="rotations" />}
          <Button
            onClick={() => {
              openCreate();
            }}
            disabled={!canCreate}
            disabledWhy="You do not have permission to create records"
          >
            New {descriptor.singular}
          </Button>
        </>
      }
    >
      {query.isLoading ? <p role="status">Loading records…</p> : null}
      {query.error ? (
        <p role="alert" className="text-err">
          Could not load records.
        </p>
      ) : null}
      {!query.isLoading && !query.error && rows.length ? (
        <DataTable
          data={rows}
          columns={columns}
          getRowId={(row) => String(row.id ?? row.name ?? '')}
        />
      ) : null}
      {!query.isLoading && !query.error && !rows.length ? (
        <p className="rounded-panel border border-dashed border-line p-8 text-center text-muted">
          No {descriptor.label.toLowerCase()} found.
        </p>
      ) : null}
      <DetailsPanel
        open={creating || !!selected}
        title={
          creating
            ? `New ${descriptor.singular}`
            : `${descriptor.label} details`
        }
        onClose={close}
        kind={descriptor.kind}
      >
        <RecordForm
          key={formKey}
          fields={descriptor.fields.map((field) =>
            fieldToSchema(field, formValues),
          )}
          onSubmit={save}
        />
        {selected?.id && writable ? (
          <Button
            variant="danger"
            className="mt-4"
            onClick={() => void remove()}
          >
            Archive
          </Button>
        ) : null}
      </DetailsPanel>
      <ToastTray />
    </CollectionPage>
  );
}

export function ConfigurationHome({ session }: { session?: Session }) {
  const descriptors = useConfigDescriptors(session?.orgId, session?.deptId);
  const [kind, setKind] = useState<(typeof COLLECTION_KINDS)[number]>(
    COLLECTION_KINDS[0],
  );
  const map = descriptors.data ?? {};
  const descriptor = map[kind];
  return (
    <div className="space-y-4">
      <div
        className="flex flex-wrap gap-2"
        role="tablist"
        aria-label="Configuration catalogues"
      >
        {COLLECTION_KINDS.map((item) => (
          <Button
            key={item}
            variant={item === kind ? 'primary' : 'secondary'}
            onClick={() => setKind(item)}
          >
            {map[item]?.label ?? item}
          </Button>
        ))}
      </div>
      {descriptor ? (
        <CollectionCatalogue descriptor={descriptor} session={session} />
      ) : (
        <p role="status">Loading configuration descriptors…</p>
      )}
    </div>
  );
}

export function descriptorFormFields(
  descriptor: ConfigDescriptor,
): FieldSchema[] {
  return descriptor.fields.map((field) => fieldToSchema(field));
}
