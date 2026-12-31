/** Organisation-admin governance authoring. The API remains the source of truth for lifecycle and validation. */
import {
  ORG_FLOOR_ALLOWED_KINDS,
  RULE_KINDS,
  RULE_NUMBER_FIELD,
  WEEKDAY_SHORT_LABELS,
} from './generated.js';
import {
  badge,
  byLabel,
  button,
  confirmAction,
  departmentToday,
  departmentWeekend,
  el,
  emptyLine,
  formDialog,
  helpButton,
  notify,
  readFailed,
  statusBadge,
} from './dom.js';
import { get, onSessionReset, request, sessionChanged } from './api.js';
import { skeleton, working } from './loading.js';
import { dockPanel } from './side_panel.js';

type Floor = {
  id: string;
  name: string;
  kind: string;
  definition: Record<string, any>;
  status: 'proposed' | 'active' | 'retired';
  starts_on: string;
  ends_on?: string | null;
  proposed_by?: string;
  approved_by?: string;
  revision: number;
};

type Blueprint = {
  id: string;
  name: string;
  description: string;
  rule_kind: string;
  definition_json: Record<string, any>;
  status: 'draft' | 'published' | 'archived';
  revision: number;
  published_revision: number | null;
  content_hash: string;
  published_content_hash?: string | null;
};

const labelFor = (kind: string) => RULE_KINDS.find(row => row[0] === kind)?.[1] || kind;
const fieldFor = (kind: string) => (RULE_NUMBER_FIELD as Record<string, readonly [string, string]>)[kind]?.[0] || '';

const numberValue = (value: string, label: string, required = true) => {
  if (!value.trim()) {
    if (!required) return undefined;
    throw new Error(`${label} is required`);
  }
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) throw new Error(`${label} must be a number`);
  return parsed;
};

const formValues = (form: HTMLFormElement) => {
  const data = new FormData(form);
  return {
    ...Object.fromEntries([...data.entries()].map(([key, value]) => [key, String(value)])),
    weekdays: data.getAll('weekdays').map(String),
  } as Record<string, any>;
};

const ruleDefinition = (kind: string, values: Record<string, any>) => {
  const rule: Record<string, any> = { kind };
  if (kind === 'restriction') {
    if (!values.weekdays?.length) throw new Error('Select at least one weekday.');
    rule.weekdays = values.weekdays.map(Number);
    rule.start_time = values.start_time || '00:00';
    rule.end_time = values.end_time || '24:00';
  } else if (kind === 'max_hours') {
    rule.hours = numberValue(values.amount, 'Hours');
    rule.window = values.window || 'week';
    rule.window_days = rule.window === 'rolling' ? numberValue(values.window_days, 'Window days') : 7;
    rule.include_overtime = values.include_overtime === 'on';
  } else if (kind === 'max_duties') {
    rule.maximum = numberValue(values.amount, 'Maximum duties');
    rule.window = values.window || 'week';
    rule.window_days = rule.window === 'rolling' ? numberValue(values.window_days, 'Window days') : 7;
    rule.include_overtime = values.include_overtime === 'on';
    rule.group_by = values.group_by || 'all';
  } else if (kind === 'max_consecutive_days') {
    rule.maximum = numberValue(values.amount, 'Days in a row');
    rule.include_overtime = values.include_overtime === 'on';
    rule.overtime_extension_days = 0;
  } else if (kind === 'max_consecutive_weekends') {
    rule.maximum = numberValue(values.amount, 'Weekends in a row');
    const weekend = departmentWeekend();
    rule.weekend_start = numberValue(values.weekend_start || String(weekend.weekend_start), 'Weekend start');
    rule.weekend_days = numberValue(values.weekend_days || String(weekend.weekend_days), 'Weekend length');
    rule.overtime_only = false;
  } else if (fieldFor(kind)) {
    rule[fieldFor(kind)] = numberValue(values.amount, (RULE_NUMBER_FIELD as Record<string, readonly [string, string]>)[kind][1]);
  }
  return {
    schema_version: 1,
    scope: {},
    severity: 'mandatory',
    strength: 'medium',
    balance_between_people: true,
    exception_allowed: false,
    rule,
  };
};

const field = (label: string, name: string, type = 'text', value = '', required = false) => {
  const input = el('input', { name, type, value, required });
  return el('label', { class: 'field' }, el('span', { class: 'field-label' }, label), input);
};

const checkbox = (label: string, name: string, checked: boolean, value?: string) => {
  const input = el('input', { name, type: 'checkbox', checked, ...(value === undefined ? {} : { value }) });
  return el('label', { class: 'checkbox' }, input, el('span', {}, label));
};

const selectField = (
  label: string,
  name: string,
  choices: readonly [string, string][],
  value = '',
) => {
  const select = el(
    'select',
    { name },
    ...choices.map(([choice, text]) => el('option', { value: choice, selected: choice === value }, text)),
  );
  return el('label', { class: 'field' }, el('span', { class: 'field-label' }, label), select);
};

const tabs = (labels: string[], active: string, onChange: (value: string) => void) => {
  const list = el('div', { class: 'tabs', role: 'tablist' });
  const entries: HTMLButtonElement[] = [];
  for (const label of labels) {
    const tab = button(label, () => {
      entries.forEach(entry => {
        const selected = entry === tab;
        entry.setAttribute('aria-selected', String(selected));
        entry.classList.toggle('active', selected);
      });
      onChange(label);
    }, label === active ? 'ghost active' : 'ghost', { role: 'tab', 'aria-selected': String(label === active) }) as HTMLButtonElement;
    entries.push(tab);
    list.append(tab);
  }
  return list;
};

const kpis = (rows: { status: string }[], words: ReadonlyArray<readonly [string, string, string]>) =>
  el('div', { class: 'actions gov-kpis' }, ...words.map(([label, status, tone]) =>
    badge(`${rows.filter(row => row.status === status).length} ${label}`, tone as any)));

const help = (label: string, text: string) => helpButton(label, text);

const summary = (kind: string, definition: Record<string, any>) => {
  const rule = (definition.rule || definition) as Record<string, any>;
  if (kind === 'restriction') {
    const days = (rule.weekdays || []).map((day: number) => WEEKDAY_SHORT_LABELS[day]).join('–');
    return `${labelFor(kind)} · ${days || 'all days'} ${rule.start_time || '00:00'}–${rule.end_time || '24:00'}`;
  }
  const fieldName = fieldFor(kind);
  const value = rule[fieldName];
  if (value === undefined || value === null || value === '') return labelFor(kind);
  const unit = fieldName === 'hours' ? ' h' : fieldName === 'minutes' ? ' min' : '';
  const window = rule.window === 'rolling' ? ` / ${rule.window_days} days` : rule.window ? ` / ${rule.window}` : '';
  return `${labelFor(kind)} · ${value}${unit}${window}`;
};

const inspect = (title: string, row: Floor | Blueprint) => {
  dockPanel({key:'org-governance', item: row.id, title: `Inspect ${title}`, sub: 'Structured details for this governance record.', width: 560, build: ({ body }) => {
    const definition = 'definition' in row ? row.definition : row.definition_json;
    const hash = 'content_hash' in row ? row.content_hash : undefined;
    const fact = (label: string, value: string | HTMLElement) => el('div', {}, el('dt', {}, label), el('dd', {}, value));
    body.append(
      el('dl', { class: 'rule-facts' },
        fact('Name', row.name),
        fact('Status', statusBadge(row.status)),
        fact('Revision', el('span', { class: 'ct-mono' }, `v${row.revision}`)),
        hash ? fact('Content hash', el('span', { class: 'ct-mono' }, hash)) : '',
        'starts_on' in row ? fact('Effective from', row.starts_on) : '',
      ),
      el('p', { class: 'muted' }, summary('kind' in row ? row.kind : row.rule_kind, definition)),
      el('details', {}, el('summary', {}, 'Definition'),
        el('pre', { class: 'bp-preview ct-mono gov-definition' }, JSON.stringify(definition, null, 2))),
    );
  }});
};

const floorRuleFields = (kind: string) => {
  const fields: HTMLElement[] = [];
  if (kind === 'restriction') {
    fields.push(el('fieldset', { class: 'multi-field' }, el('legend', {}, 'Weekdays'),
      el('div', { class: 'check-grid' }, ...WEEKDAY_SHORT_LABELS.map((day, index) =>
        checkbox(day, 'weekdays', index < 5, String(index))))));
    fields.push(field('Start time', 'start_time', 'time', '00:00', true));
    fields.push(field('End time', 'end_time', 'time', '17:00', true));
  } else if (kind === 'max_hours' || kind === 'max_duties') {
    fields.push(field(kind === 'max_hours' ? 'Hours' : 'Maximum duties', 'amount', 'number', '', true));
    fields.push(selectField('Window', 'window', [['day', 'Day'], ['week', 'Week'], ['rolling', 'Rolling window']], 'week'));
    fields.push(field('Window days', 'window_days', 'number', '7', true));
    fields.push(checkbox('Include overtime', 'include_overtime', true));
    if (kind === 'max_duties') fields.push(selectField('Group duties by', 'group_by', [['all', 'All duties'], ['supervisor', 'Supervisor'], ['weekday', 'Weekday']], 'all'));
  } else if (kind === 'max_consecutive_days') {
    fields.push(field('Days in a row', 'amount', 'number', '', true));
    fields.push(checkbox('Include overtime', 'include_overtime', true));
  } else if (kind === 'max_consecutive_weekends') {
    const weekend = departmentWeekend();
    fields.push(field('Weekends in a row', 'amount', 'number', '', true));
    fields.push(selectField('Weekend starts', 'weekend_start', WEEKDAY_SHORT_LABELS.map((day, index) => [String(index), day] as [string, string]), String(weekend.weekend_start)));
    fields.push(field('Weekend length', 'weekend_days', 'number', String(weekend.weekend_days), true));
  } else {
    fields.push(field((RULE_NUMBER_FIELD as Record<string, readonly [string, string]>)[kind]?.[1] || 'Value', 'amount', 'number', '', true));
  }
  return fields;
};

function floorEditor(refresh: () => Promise<void>) {
  formDialog('Propose compliance floor', 'Mandatory across every department. A second org admin activates it.', form => {
    const choices = ORG_FLOOR_ALLOWED_KINDS.map(kind => [kind, labelFor(kind)] as [string, string]);
    const kind = selectField('Rule kind', 'kind', choices, choices[0][0]);
    const ruleFields = el('div', { class: 'form-grid' });
    const render = () => {
      const selected = (kind.querySelector('select') as HTMLSelectElement).value;
      ruleFields.replaceChildren(...floorRuleFields(selected));
      const window = ruleFields.querySelector<HTMLSelectElement>('[name="window"]');
      const days = ruleFields.querySelector<HTMLElement>('[name="window_days"]')?.closest('label');
      const sync = () => {
        const rolling = window?.value === 'rolling';
        if (days) days.hidden = !rolling;
        const input = days?.querySelector<HTMLInputElement>('[name="window_days"]');
        if (input) input.disabled = !rolling;
      };
      window?.addEventListener('change', sync);
      sync();
    };
    const details = el('div', { class: 'form-grid' }, field('Name', 'name', 'text', '', true), kind,
      field('Effective from', 'starts_on', 'date', departmentToday(), true),
      field('Effective until (optional)', 'ends_on', 'date'), field('Rationale (optional)', 'reason', 'text'));
    form.append(details, ruleFields);
    kind.addEventListener('change', render);
    render();
    return async () => {
      const wait = working('Proposing compliance floor…'); form.append(wait);
      try {
        const values = formValues(form);
        await request('/api/organisation/compliance-floors', { method: 'POST', body: JSON.stringify({
          name: values.name, kind: values.kind, definition: ruleDefinition(values.kind, values),
          starts_on: values.starts_on, ends_on: values.ends_on || null, ...(values.reason ? { reason: values.reason } : {}),
        }) });
        notify('Compliance floor proposed'); await refresh();
      } finally { wait.remove(); }
    };
  }, 'Propose');
}

function blueprintEditor(row: Blueprint | undefined, refresh: () => Promise<void>) {
  formDialog(row ? 'Revise policy blueprint' : 'New policy blueprint',
    'Published revisions notify departments. Existing rotas stay unchanged.', form => {
      const choices = RULE_KINDS.filter(([kind]) => kind !== 'handover_overlap' && kind !== 'team_lead_requirement')
        .map(([kind, label]) => [kind, label] as [string, string]);
      const selected = row?.rule_kind || 'min_rest';
      const kind = selectField('Rule kind', 'rule_kind', choices, selected);
      const amount = field('Primary value', 'amount', 'number', String(row?.definition_json?.rule?.[fieldFor(selected)] ?? ''));
      const advanced = el('textarea', { name: 'advanced', class: 'ct-mono', rows: 5 },
        row ? JSON.stringify(row.definition_json, null, 2) : '') as HTMLTextAreaElement;
      let advancedModified = false;
      advanced.addEventListener('input', () => { advancedModified = true; });
      const advancedDetails = el('details', { class: 'span-2 field' }, el('summary', {}, 'Advanced definition (JSON)'), advanced);
      form.append(el('div', { class: 'form-grid' }, field('Name', 'name', 'text', row?.name || '', true),
        field('Description', 'description', 'text', row?.description || ''), kind, amount, advancedDetails));
      kind.addEventListener('change', () => {
        const newKind = (kind.querySelector('select') as HTMLSelectElement).value;
        amount.querySelector('input')!.value = String(row?.definition_json?.rule?.[fieldFor(newKind)] ?? '');
      });
      return async () => {
        const wait = working(row ? 'Saving blueprint revision…' : 'Creating blueprint draft…'); form.append(wait);
        try {
          const values = formValues(form);
          let definition: Record<string, any>;
          if (advancedModified && values.advanced.trim()) {
            try { definition = JSON.parse(values.advanced); } catch { throw new Error('Advanced definition must be valid JSON'); }
          } else if (row && values.rule_kind === row.rule_kind) {
            definition = JSON.parse(JSON.stringify(row.definition_json));
            const primary = fieldFor(values.rule_kind);
            if (primary && values.amount.trim()) {
              definition.rule = { ...(definition.rule || {}), [primary]: numberValue(values.amount, 'Primary value') };
            }
          } else definition = ruleDefinition(values.rule_kind, values);
          const payload = { name: values.name, description: values.description || '', rule_kind: values.rule_kind,
            definition_json: definition, ...(row ? { expected_revision: row.revision } : {}) };
          await request(row ? `/api/organisation/policy-blueprints/${encodeURIComponent(row.id)}` : '/api/organisation/policy-blueprints',
            { method: row ? 'PUT' : 'POST', body: JSON.stringify(payload) });
          notify(row ? 'Blueprint revision saved' : 'Blueprint draft created'); await refresh();
        } finally { wait.remove(); }
      };
    }, 'Save');
}

const lifecycle = (title: string, description: string, label: string, run: (reason: string) => Promise<void>, refresh: () => Promise<void>, final = false) => {
  confirmAction(title, description, async reason => {
    await run(reason); notify(`${label} complete`); await refresh();
  }, label, undefined, true, final);
};

let activeFloorTab = 'Active';
let activeBlueprintTab = 'Published';
onSessionReset(() => {
  activeFloorTab = 'Active';
  activeBlueprintTab = 'Published';
});

function floorsPanel(identity: string) {
  const root = el('section', { class: 'panel', 'aria-labelledby': 'gov-floors-title' });
  const list = el('div', { class: 'bp-list' });
  let rows: Floor[] = [];
  const draw = () => {
    root.querySelector('.gov-kpis')?.replaceWith(kpis(rows, [['Active', 'active', 'ok'], ['Awaiting 2nd approval', 'proposed', 'warn'], ['Retired', 'retired', 'neutral']] as const));
    list.replaceChildren();
    const shown = rows.filter(row => activeFloorTab === 'All' || row.status === activeFloorTab.toLowerCase())
      .sort((a, b) => byLabel({ label: a.name }, { label: b.name }));
    if (!shown.length) { list.append(emptyLine('No compliance floors in this view.')); return; }
    for (const row of shown) {
      const actions: HTMLElement[] = [];
      if (row.status === 'proposed') actions.push(row.proposed_by === identity
        ? badge('Awaiting another org admin', 'warn', '', { tip: 'The proposer cannot approve this floor.' })
        : button('Approve & activate', () => lifecycle('Activate compliance floor', 'A second admin approval makes this mandatory floor active.', 'Activation',
          () => request(`/api/organisation/compliance-floors/${encodeURIComponent(row.id)}/activate`, { method: 'POST' }), load)));
      if (row.status === 'active') actions.push(row.proposed_by === identity
        ? badge('Awaiting another org admin', 'warn', '', { tip: 'The proposer cannot retire this floor.' })
        : button('Retire', () => lifecycle('Retire compliance floor', 'Retiring stops this floor applying to future scheduling.', 'Retirement',
          () => request(`/api/organisation/compliance-floors/${encodeURIComponent(row.id)}/retire`, { method: 'POST' }), load)));
      if (row.status === 'retired') actions.push(row.proposed_by === identity
        ? badge('Awaiting another org admin', 'warn', '', { tip: 'The proposer cannot restore this floor.' })
        : button('Restore', () => lifecycle('Restore compliance floor', 'Restoring makes this mandatory floor active again.', 'Restoration',
          () => request(`/api/organisation/compliance-floors/${encodeURIComponent(row.id)}/restore`, { method: 'POST' }), load)));
      actions.push(button('Inspect', () => inspect('compliance floor', row), 'ghost'));
      list.append(el('article', { class: 'bp-row gov-row' },
        el('div', { class: 'bp-head' },
          el('div', { class: 'bp-title' }, el('strong', {}, row.name), badge('Mandatory floor', 'neutral'),
            row.status === 'proposed' ? badge('Needs 2nd approval', 'warn') : statusBadge(row.status)),
          el('div', { class: 'bp-actions' }, ...actions)),
        el('div', { class: 'bp-desc' }, summary(row.kind, row.definition)),
        el('div', { class: 'muted bp-desc' }, `Effective ${row.starts_on}${row.ends_on ? ` · until ${row.ends_on}` : ''}`)));
    }
  };
  const load = async () => {
    list.replaceChildren(skeleton('lines', 'Loading compliance floors…'));
    try { rows = (await get<{ floors: Floor[] }>('/api/organisation/compliance-floors', { fresh: true })).floors; draw(); }
    catch (error) { if (!sessionChanged(error)) list.replaceChildren(readFailed('compliance floors', error, () => void load())); }
  };
  root.append(el('div', { class: 'bp-head' }, el('div', { class: 'field-head' }, el('h2', { id: 'gov-floors-title' }, 'Compliance floors'), help('About compliance floors', 'Mandatory across all departments. A second org admin approves each proposal.')),
    button('+ Propose floor', () => floorEditor(load), 'primary')), kpis([], [['Active', 'active', 'ok'], ['Awaiting 2nd approval', 'proposed', 'warn'], ['Retired', 'retired', 'neutral']] as const),
    tabs(['Active', 'Proposed', 'Retired', 'All'], activeFloorTab, value => { activeFloorTab = value; draw(); }), list);
  void load(); return root;
}

function blueprintsPanel() {
  const root = el('section', { class: 'panel', 'aria-labelledby': 'gov-blueprints-title' });
  const list = el('div', { class: 'bp-list' }); let rows: Blueprint[] = [];
  const load = async () => {
    list.replaceChildren(skeleton('lines', 'Loading policy blueprints…'));
    try { rows = (await get<{ blueprints: Blueprint[] }>('/api/organisation/policy-blueprints', { fresh: true })).blueprints; draw(); }
    catch (error) { if (!sessionChanged(error)) list.replaceChildren(readFailed('policy blueprints', error, () => void load())); }
  };
  const draw = () => {
    root.querySelector('.gov-kpis')?.replaceWith(kpis(rows, [['Published', 'published', 'ok'], ['Draft', 'draft', 'draft'], ['Archived', 'archived', 'neutral']] as const));
    list.replaceChildren();
    const shown = rows.filter(row => activeBlueprintTab === 'All' || row.status === activeBlueprintTab.toLowerCase())
      .sort((a, b) => byLabel({ label: a.name }, { label: b.name }));
    if (!shown.length) { list.append(emptyLine('No policy blueprints in this view.')); return; }
    for (const row of shown) {
      const actions: HTMLElement[] = [];
      if (row.status === 'draft') {
        actions.push(button('Edit', () => blueprintEditor(row, load), 'secondary'));
        actions.push(button('Publish', () => lifecycle('Publish policy blueprint', 'Publishing notifies departments that a new template is available.', 'Publication',
          () => request(`/api/organisation/policy-blueprints/${encodeURIComponent(row.id)}/publish`, { method: 'POST' }), load, true), 'primary'));
      }
      if (row.status !== 'archived') actions.push(button('Archive', () => lifecycle('Archive policy blueprint', 'Archiving stops new adoption while keeping existing departments unchanged.', 'Archive',
        () => request(`/api/organisation/policy-blueprints/${encodeURIComponent(row.id)}/archive`, { method: 'POST' }), load)));
      if (row.status === 'published') actions.unshift(button('New revision', () => blueprintEditor(row, load), 'secondary'));
      actions.push(button('Inspect', () => inspect('policy blueprint', row), 'ghost'));
      const revision = row.status === 'published' ? (row.published_revision ?? row.revision) : row.revision;
      const fullHash = (row.status === 'published' ? (row.published_content_hash ?? row.content_hash) : row.content_hash) || '';
      const hash = fullHash.slice(0, 8);
      list.append(el('article', { class: 'bp-row gov-row' },
        el('div', { class: 'bp-head' },
          el('div', { class: 'bp-title' }, el('strong', {}, row.name), badge(labelFor(row.rule_kind), 'neutral'), statusBadge(row.status),
            badge(`v${revision} · #${hash}`, 'neutral', 'mono', { tip: fullHash })),
          el('div', { class: 'bp-actions' }, ...actions)),
        el('div', { class: 'bp-desc' }, row.description || summary(row.rule_kind, row.definition_json))));
    }
  };
  root.append(el('div', { class: 'bp-head' }, el('div', { class: 'field-head' }, el('h2', { id: 'gov-blueprints-title' }, 'Policy blueprints'),
    help('About policy blueprints', 'Copy-on-adopt templates for departments. Publishing never mutates existing rotas.')),
    button('+ New blueprint', () => blueprintEditor(undefined, load), 'primary')), kpis([], [['Published', 'published', 'ok'], ['Draft', 'draft', 'draft'], ['Archived', 'archived', 'neutral']] as const),
    tabs(['Published', 'Draft', 'Archived', 'All'], activeBlueprintTab, value => { activeBlueprintTab = value; draw(); }), list);
  void load(); return root;
}

export function organisationGovernance(identity: string, _refresh: () => void) {
  return el('div', { class: 'org-governance' }, floorsPanel(identity), blueprintsPanel());
}
