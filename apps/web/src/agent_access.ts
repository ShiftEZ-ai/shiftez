/** Read-only agent access: signed-out OAuth continuation, standalone OAuth consent screen, and the
 *  Connected agents collections for administrators (Configuration › Access & connections › Connected agents)
 *  and individuals (People › person › Access › Connected agents). */
import {
  alive, armed, badge, button, dateUnits, el, emptyLine, footerStatus, formatDate, formatTime,
  iconButton, note, notify, plural, sectionHead, signedOutCard, table, unavailableNote, type Tone,
} from './dom.js';
import {documentTitle} from './brand.js';
import {
  ApiError, command, get, onSessionReset, readOutcome, request, sessionChanged,
  type ReadOutcome,
} from './api.js';
import {skeleton} from './loading.js';
import {dataTable, renderPager, type Column} from './table_view.js';
import {personLink} from './person_label.js';
import {kindLabel} from './config_kinds.js';
import type {AgentCallList, AgentCallRow, AgentConsentDetails, AgentConsentResult, AgentGrantList, AgentGrantRow} from './generated.js';

export const CONSENT_HASH = '#agent-consent';
export const PREAUTH_QUERY = 'agent_authorize';
export const AUTHORIZE_PATH = '/oauth/authorize';
export const AUTHORIZE_STORAGE_KEY = 'shiftez.agent_authorize';

/** ponytail: mirrors _AUTHORIZE_LIMITS / _REQUEST_BYTES in apps/api/services/agent_oauth.py (8 KB client-side cap before
 *  server validation); upgrade path: export these constants from packages/contracts/schemas.py into generated.ts. */
export const AUTHORIZE_LIMITS: Readonly<Record<string, number>> = {
  response_type: 16,
  client_id: 2048,
  redirect_uri: 2048,
  resource: 2048,
  scope: 128,
  state: 1024,
  code_challenge: 43,
  code_challenge_method: 8,
};
export const AUTHORIZE_MAX_BYTES = 8192;

const REQUIRED_AUTHORIZE_KEYS = [
  'client_id',
] as const;

export type ConsentErrorCode = 'off' | 'expired' | 'invalid' | 'account';
export type ConsentRoute =
  | {kind: 'resume'}
  | {kind: 'consent'; consentId: string}
  | {kind: 'error'; code: ConsentErrorCode};

const CONSENT_ERRORS: Readonly<Record<ConsentErrorCode, {title: string; message: string}>> = {
  off: {title: 'Agent access is off', message: 'Agent access is off in this department.'},
  expired: {title: 'This request has expired', message: 'Start the connection again from the agent.'},
  invalid: {title: 'This connection request is not valid', message: 'Nothing was shared.'},
  account: {title: 'This account cannot connect agents', message: 'Nothing was shared.'},
};

const SCOPE_SUMMARY: Readonly<Record<string, string>> = {
  'employee.read': 'Read only',
};

const SCOPE_DESCRIPTION: Readonly<Record<string, string>> = {
  'employee.read': 'Read only: your schedule and duties, colleagues as you see them, your requests, announcements, notifications and leave balances',
};

/** Short scope words for the Connected agents collection column. */
export function scopeSummary(scopes: readonly string[]): string {
  const words = [...new Set(scopes.map(s => SCOPE_SUMMARY[s] || 'Read only'))];
  return words.length ? words.join(', ') : 'Read only';
}

/** Full plain-language scope description for the OAuth consent screen. */
export function consentScopeWords(scopes: readonly string[]): string {
  const words = [...new Set(scopes.map(s => SCOPE_DESCRIPTION[s] || 'Read only'))];
  return words.length ? words.join('; ') : SCOPE_DESCRIPTION['employee.read'];
}

function utf8Bytes(value: string): number {
  if (typeof TextEncoder !== 'undefined') return new TextEncoder().encode(value).length;
  return unescape(encodeURIComponent(value)).length;
}

function defaultStorage(): Storage | null {
  try {
    return typeof sessionStorage !== 'undefined' ? sessionStorage : null;
  } catch {
    return null;
  }
}

/** Validate an authorize query string against the server's exact field and byte bounds. */
export function validateAuthorizeQuery(raw: string): string | null {
  if (!raw || typeof raw !== 'string') return null;
  if (utf8Bytes(raw) > AUTHORIZE_MAX_BYTES) return null;
  if (raw.includes('\0')) return null;
  const seen = new Set<string>();
  const entries: [string, string][] = [];
  for (const part of raw.split('&')) {
    if (!part) return null;
    const eq = part.indexOf('=');
    let key: string, value: string;
    try {
      key = decodeURIComponent((eq < 0 ? part : part.slice(0, eq)).replaceAll('+', ' '));
      value = decodeURIComponent((eq < 0 ? '' : part.slice(eq + 1)).replaceAll('+', ' '));
    } catch {
      return null;
    }
    if (!Object.prototype.hasOwnProperty.call(AUTHORIZE_LIMITS, key)) return null;
    if (seen.has(key)) return null;
    if (key.includes('\0') || value.includes('\0')) return null;
    if (value.length > AUTHORIZE_LIMITS[key]) return null;
    seen.add(key);
    entries.push([key, value]);
  }
  for (const req of REQUIRED_AUTHORIZE_KEYS) {
    const found = entries.find(([k]) => k === req);
    if (!found || !found[1]) return null;
  }
  const normalized = new URLSearchParams(entries).toString();
  if (!normalized || utf8Bytes(normalized) > AUTHORIZE_MAX_BYTES) return null;
  return normalized;
}

/** Clear any stashed authorize request from sessionStorage. */
export function clearAuthorizeRequest(storage: Storage | null = defaultStorage()): void {
  try {
    storage?.removeItem(AUTHORIZE_STORAGE_KEY);
  } catch {
    /* storage unavailable */
  }
}

/** Validate and save a bounded authorize request in sessionStorage. Returns false and clears on invalid input. */
export function stashAuthorizeRequest(raw: string, storage: Storage | null = defaultStorage()): boolean {
  const normalized = validateAuthorizeQuery(raw);
  if (!normalized || !storage) {
    clearAuthorizeRequest(storage);
    return false;
  }
  try {
    storage.setItem(AUTHORIZE_STORAGE_KEY, normalized);
    return true;
  } catch {
    clearAuthorizeRequest(storage);
    return false;
  }
}

/** Consume the stashed authorize request once (cleared immediately before returning). */
export function takeAuthorizeRequest(storage: Storage | null = defaultStorage()): string | null {
  let raw: string | null = null;
  try {
    raw = storage?.getItem(AUTHORIZE_STORAGE_KEY) ?? null;
  } catch {
    raw = null;
  }
  clearAuthorizeRequest(storage);
  if (!raw) return null;
  return validateAuthorizeQuery(raw);
}

/** Capture `?agent_authorize=...` on page load into sessionStorage and return the cleaned short return address. */
export function capturePreauthFromLocation(
  href: string,
  storage: Storage | null = defaultStorage(),
): {captured: boolean; invalid: boolean; nextUrl?: string} {
  let url: URL;
  try {
    url = new URL(href);
  } catch {
    return {captured: false, invalid: false};
  }
  if (!url.searchParams.has(PREAUTH_QUERY)) return {captured: false, invalid: false};
  const raw = url.searchParams.get(PREAUTH_QUERY) || '';
  url.searchParams.delete(PREAUTH_QUERY);
  const ok = stashAuthorizeRequest(raw, storage);
  const query = url.searchParams.toString();
  const base = url.pathname + (query ? '?' + query : '');
  return ok
    ? {captured: true, invalid: false, nextUrl: base + CONSENT_HASH}
    : {captured: true, invalid: true, nextUrl: base + CONSENT_HASH + '?error=invalid'};
}

/** Parse `#agent-consent`, `#agent-consent/<id>`, or `#agent-consent?error=<code>`. */
export function parseConsentHash(hash: string): ConsentRoute | null {
  if (hash === CONSENT_HASH) return {kind: 'resume'};
  if (hash.startsWith(CONSENT_HASH + '?')) {
    const code = new URLSearchParams(hash.slice(CONSENT_HASH.length + 1)).get('error') || '';
    const normalized: ConsentErrorCode = code === 'off' || code === 'expired' || code === 'account' || code === 'invalid' ? code : 'invalid';
    return {kind: 'error', code: normalized};
  }
  if (hash.startsWith(CONSENT_HASH + '/')) {
    const raw = hash.slice(CONSENT_HASH.length + 1);
    if (!raw || raw.includes('/') || raw.includes('?')) return {kind: 'error', code: 'invalid'};
    try {
      const consentId = decodeURIComponent(raw).trim();
      if (!consentId || /[\s/]/.test(consentId)) return {kind: 'error', code: 'invalid'};
      return {kind: 'consent', consentId};
    } catch {
      return {kind: 'error', code: 'invalid'};
    }
  }
  return null;
}

// Per-account cache of whether any admin-visible grants exist when agent access is off.
let adminGrantsCount: number | null = null;
onSessionReset(() => {
  adminGrantsCount = null;
});

export const knownAdminAgentGrants = (): number | null => adminGrantsCount;
export const noteAdminAgentGrants = (count: number): void => {
  adminGrantsCount = count;
};

/** Probe `/api/agent-grants` once to decide Configuration nav visibility when agent access is off. */
export async function probeAdminAgentGrants(): Promise<number | null> {
  const outcome = await readOutcome(() => get<AgentGrantList>('/api/agent-grants'), r => r.grants.length === 0);
  if (outcome.status === 'unavailable') return null;
  adminGrantsCount = outcome.data.grants.length;
  return adminGrantsCount;
}

function formatStamp(iso: string, zone: string): HTMLElement {
  return el('span', {}, dateUnits([formatDate(iso, zone)]), el('small', {class: 'muted'}, ' ' + formatTime(iso, zone)));
}

function agentCell(row: AgentGrantRow): HTMLElement {
  return el(
    'span',
    {class: 'agent-cell'},
    el('span', {class: 'agent-name'}, row.client_name),
    row.client_host ? el('small', {class: 'muted agent-host'}, row.client_host) : null,
  );
}

export interface AgentGrantsCollectionOptions {
  mode: 'admin' | 'person';
  id: string;
  grants: AgentGrantRow[];
  zone: string;
  revokeReason: string;
  onRevoked: () => Promise<void> | void;
  navigate?: (route: string) => void;
  resultScope?: () => string;
}

/** Shared Connected agents collection used by both Configuration › Connected agents and Person › Access. */
export function renderAgentGrantsCollection(opts: AgentGrantsCollectionOptions): HTMLElement {
  const columns: Column<AgentGrantRow>[] = [
    ...(opts.mode === 'admin'
      ? [{
          key: 'person',
          label: 'Person',
          text: (r: AgentGrantRow) => r.display_name,
          facet: (r: AgentGrantRow) => r.display_name,
          sort: (r: AgentGrantRow) => r.display_name,
          cell: (r: AgentGrantRow) => opts.navigate ? personLink(r.person_id, r.display_name, opts.navigate) : el('span', {}, r.display_name),
        }]
      : []),
    {
      key: 'agent',
      label: 'Agent',
      text: r => [r.client_name, r.client_host].filter(Boolean).join(' '),
      facet: r => r.client_name,
      sort: r => r.client_name,
      cell: r => agentCell(r),
    },
    {
      key: 'access',
      label: 'Access',
      text: r => scopeSummary(r.scopes),
      facet: r => scopeSummary(r.scopes),
      sort: r => scopeSummary(r.scopes),
      cell: r => scopeSummary(r.scopes),
    },
    {
      key: 'connected',
      label: 'Connected',
      text: r => formatDate(r.connected_at, opts.zone),
      sort: r => r.connected_at,
      cell: r => formatStamp(r.connected_at, opts.zone),
    },
    {
      key: 'last_used',
      label: 'Last used',
      text: r => r.last_used_at ? formatDate(r.last_used_at, opts.zone) : 'Not used yet',
      sort: r => r.last_used_at || '',
      cell: r => r.last_used_at ? formatStamp(r.last_used_at, opts.zone) : el('span', {class: 'muted'}, 'Not used yet'),
    },
  ];
  const table = dataTable<AgentGrantRow>({
    id: opts.id,
    noun: ['connected agent', 'connected agents'],
    rows: opts.grants,
    rowId: r => r.id,
    columns,
    searchLabel: 'Search connected agents',
    searchPlaceholder: opts.mode === 'admin' ? 'Person or agent' : 'Agent or access',
    defaults: {sort: ['last_used', 'desc']},
    ...(opts.mode === 'admin'
      ? {countNote: rows => plural(new Set(rows.map(r => r.person_id)).size, 'person', 'people')}
      : {scroll: 'page' as const, groupable: false as const}),
    ...(opts.resultScope ? {resultScope: opts.resultScope} : {}),
    rowLabel: r => `${r.client_name} for ${r.display_name}`,
    rowButtons: r => r.can_revoke
      ? [armed(
          button(
            'Revoke',
            async () => {
              try {
                await command('agent_grant.revoke', {reason: opts.revokeReason}, r.id, r.revision);
              } catch (err) {
                if (err instanceof ApiError && err.code === 'AGENT_GRANT_REVOKED') {
                  notify(`${r.client_name} was already revoked.`, 'info');
                  await opts.onRevoked();
                  return;
                }
                throw err;
              }
              notify(`${r.client_name} no longer has access.`);
              await opts.onRevoked();
            },
            'danger small',
            {'aria-label': `Revoke ${r.client_name} for ${r.display_name}`},
          ),
          'Revoke access?',
          undefined,
          'agent-grant:' + r.id,
        )]
      : [],
  });
  return el('div', {class: opts.mode === 'person' ? 'agent-grants agent-grants-person' : 'agent-grants'}, table.root);
}

function offNotice(linkToDepartment: boolean, navigate?: (route: string) => void): HTMLElement {
  const banner = note('Agent access is off in this department.', 'warning');
  if (linkToDepartment) {
    const link = el('a', {href: '#configuration/ai-and-agents'}, kindLabel('ai'));
    if (navigate) {
      link.addEventListener('click', e => {
        e.preventDefault();
        navigate('configuration/ai-and-agents');
      });
    }
    banner.append(' ', link);
  }
  return banner;
}

const AGENT_CALLS_PAGE_SIZE = 25;

function agentCallOutcomeTone(outcome: string): Tone {
  if (outcome === 'OK') return 'ok';
  if (outcome === 'INVALID_PARAMS' || outcome.includes('RATE_LIMIT')) return 'warn';
  return 'err';
}

function agentCallClientCell(row: AgentCallRow): HTMLElement {
  return el(
    'span',
    {class: 'agent-call-client'},
    el('span', {class: 'agent-name'}, row.client_name),
    row.client_host ? el('small', {class: 'muted agent-host'}, row.client_host) : null,
  );
}

function agentCallReferenceCell(row: AgentCallRow): HTMLElement {
  const copy = iconButton(
    `Copy reference ${row.correlation_id}`,
    'copy',
    async () => {
      try {
        await navigator.clipboard.writeText(row.correlation_id);
        notify('Reference copied.');
      } catch {
        notify('Copying is blocked here. The reference is ' + row.correlation_id, 'info');
      }
    },
    {class: 'bare', 'data-tip': `Copy ${row.correlation_id}`},
  );
  return el('span', {class: 'agent-call-ref'}, el('span', {class: 'mono'}, row.correlation_id), copy);
}

/** Read-only Recent agent calls panel (permitted admins, auditors and operators). */
export function recentAgentCallsSection(opts: {
  zone: string;
  read?: (offset: number, limit: number) => Promise<AgentCallList>;
}): HTMLElement {
  const readFn = opts.read ?? ((offset: number, limit: number) =>
    get<AgentCallList>(`/api/agent-calls?offset=${offset}&limit=${limit}`));
  const section = el('section', {class: 'panel agent-calls-section'});
  const body = el('div');
  const pager = el('div', {class: 'dt-pager'});
  section.append(sectionHead('Recent agent calls', ''), body);
  let offset = 0;

  const load = async (): Promise<void> => {
    body.replaceChildren(skeleton('table', 'Loading recent agent calls…'));
    pager.replaceChildren();
    pager.remove();
    const outcome = await readOutcome(() => readFn(offset, AGENT_CALLS_PAGE_SIZE), r => r.calls.length === 0);
    if (!alive(section)) return;  // replaced by a refresh while it read
    if (outcome.status === 'unavailable') {
      body.replaceChildren(unavailableNote('recent agent calls', outcome.error, {
        retry: () => void load(),
        what: 'recent agent calls',
      }));
      return;
    }
    const data = outcome.data;
    if (!data.calls.length) {
      body.replaceChildren(emptyLine('No agent calls recorded.'));
      return;
    }
    body.replaceChildren(table(
      ['Time', 'Account', 'Agent', 'Tool', 'Outcome', 'Reference'],
      data.calls.map(call => [
        formatStamp(call.created_at, opts.zone),
        call.identity_display_name || 'Account not available',
        agentCallClientCell(call),
        el('span', {class: 'mono'}, call.tool),
        badge(call.outcome, agentCallOutcomeTone(call.outcome)),
        agentCallReferenceCell(call),
      ]),
    ));
    const showPager = data.offset > 0 || data.has_more;
    if (showPager) {
      section.append(pager);
      renderPager(pager, {
        show: true,
        status: `${data.offset + 1}–${Math.min(data.offset + data.calls.length, data.total)} of ${data.total}`,
        hasPrevious: data.offset > 0,
        hasNext: data.has_more,
        prevLabel: 'Previous agent calls',
        nextLabel: 'Next agent calls',
        onPrevious: () => {
          offset = Math.max(0, offset - AGENT_CALLS_PAGE_SIZE);
          void load();
        },
        onNext: () => {
          offset += AGENT_CALLS_PAGE_SIZE;
          void load();
        },
      });
    }
  };
  void load();
  return section;
}

/** Configuration › Access & connections › Connected agents (desktop-only admin collection). */
export async function connectedAgentsPage(
  target: HTMLElement,
  opts: {
    zone: string;
    navigate?: (route: string) => void;
    read?: () => Promise<AgentGrantList>;
    showCalls?: boolean;
    readCalls?: (offset: number, limit: number) => Promise<AgentCallList>;
  },
): Promise<void> {
  const readFn = opts.read ?? (() => get<AgentGrantList>('/api/agent-grants'));
  const draw = async (): Promise<void> => {
    const outcome = await readOutcome(readFn, r => r.grants.length === 0);
    if (outcome.status === 'unavailable') {
      target.replaceChildren(
        sectionHead('Connected agents', ''),
        unavailableNote('connected agents', outcome.error, {retry: () => void draw(), what: 'connected agents'}),
      );
      return;
    }
    const data = outcome.data;
    noteAdminAgentGrants(data.grants.length);
    const callsSection = opts.showCalls || opts.readCalls
      ? recentAgentCallsSection({zone: opts.zone, read: opts.readCalls})
      : null;
    const pieces: (Node | null)[] = [
      sectionHead('Connected agents', ''),
      !data.enabled ? offNotice(true, opts.navigate) : null,
    ];
    if (!data.grants.length) {
      pieces.push(
        el('section', {class: 'panel'}, emptyLine('No connected agents.')),
        callsSection,
        footerStatus(el('span', {class: 'muted'}, '0 connected agents · 0 people')),
      );
    } else {
      pieces.push(
        renderAgentGrantsCollection({
          mode: 'admin',
          id: 'connected-agents',
          grants: data.grants,
          zone: opts.zone,
          revokeReason: 'Revoked from Connected agents',
          onRevoked: draw,
          navigate: opts.navigate,
        }),
        callsSection,
      );
    }
    target.replaceChildren(...pieces.filter((n): n is Node => n !== null));
  };
  await draw();
}

/** Person record › Access › Connected agents section (desktop 1440px and phone 390px).
 *  Returns null when agent access is off and no grants exist. */
export function personConnectedAgentsSection(opts: {
  personId: string;
  outcome: ReadOutcome<AgentGrantList>;
  zone: string;
  retry: () => void;
  onRevoked: () => Promise<void> | void;
}): HTMLElement | null {
  if (opts.outcome.status === 'unavailable') {
    return el(
      'section',
      {class: 'ph-section pr-card agent-grants-section'},
      el('div', {class: 'ph-head'}, el('h3', {}, 'Connected agents')),
      unavailableNote('connected agents', opts.outcome.error, {
        retry: opts.retry,
        what: 'connected agents',
        compact: true,
      }),
    );
  }
  const data = opts.outcome.data;
  if (!data.enabled && !data.grants.length) return null;
  return el(
    'section',
    {class: 'ph-section pr-card agent-grants-section'},
    el('div', {class: 'ph-head'}, el('h3', {}, 'Connected agents')),
    !data.enabled ? offNotice(false) : null,
    data.grants.length
      ? renderAgentGrantsCollection({
          mode: 'person',
          id: 'person-agent-grants',
          grants: data.grants,
          zone: opts.zone,
          revokeReason: 'Revoked from the person record',
          onRevoked: opts.onRevoked,
          resultScope: () => opts.personId,
        })
      : emptyLine('No connected agents.'),
  );
}

function consentErrorCodeFor(err: unknown): ConsentErrorCode | 'unavailable' {
  if (err instanceof ApiError) {
    if (err.code === 'AGENT_ACCESS_OFF' || (err.status === 404 && err.code === 'NOT_FOUND')) return 'off';
    if (err.code === 'AGENT_CONSENT_EXPIRED' || err.status === 404) return 'expired';
    if (err.code === 'AGENT_ACCOUNT_REQUIRED') return 'account';
    if (err.code === 'SCHEMA_INVALID' || err.status === 400 || err.status === 422) return 'invalid';
  }
  return 'unavailable';
}

export interface ConsentPageOptions {
  deployment?: string | null;
  onBack: () => void;
  navigateTo?: (url: string) => void;
  storage?: Storage | null;
  readConsent?: (consentId: string) => Promise<AgentConsentDetails>;
  decideConsent?: (consentId: string, allow: boolean) => Promise<AgentConsentResult>;
}

function mountStandaloneCard(root: Element, card: HTMLElement): void {
  card.classList.add('agent-consent-card');
  root.replaceChildren(el('main', {id: 'main', class: 'login-layout'}, el('section', {class: 'login-form-wrap'}, card)));
}

/** Render a standalone OAuth consent refusal screen (no app chrome, no Allow, role="alert", Back to the app). */
export function renderConsentError(
  root: Element,
  code: ConsentErrorCode,
  opts: Pick<ConsentPageOptions, 'deployment' | 'onBack' | 'storage'>,
): void {
  clearAuthorizeRequest(opts.storage);
  const spec = CONSENT_ERRORS[code] || CONSENT_ERRORS.invalid;
  documentTitle(spec.title);
  const heading = el('h1', {tabindex: -1}, spec.title);
  const alert = el('div', {class: 'notice error', role: 'alert'}, el('span', {}, spec.message));
  const back = button('Back to the app', () => opts.onBack(), 'secondary');
  const card = signedOutCard(opts.deployment, heading, alert, el('div', {class: 'agent-consent-back'}, back));
  mountStandaloneCard(root, card);
  heading.focus();
}

/** Standalone OAuth consent screen (no app chrome, desktop 1440px and phone 390px). */
export async function agentConsentPage(
  root: Element,
  route: Exclude<ConsentRoute, {kind: 'resume'}>,
  opts: ConsentPageOptions,
): Promise<void> {
  if (route.kind === 'error') {
    renderConsentError(root, route.code, opts);
    return;
  }
  const navigateTo = opts.navigateTo ?? ((url: string) => location.replace(url));
  const readConsent = opts.readConsent ?? ((id: string) => request<AgentConsentDetails>(`/api/agent-consents/${encodeURIComponent(id)}`));
  const decideConsent = opts.decideConsent ?? ((id: string, allow: boolean) =>
    request<AgentConsentResult>(`/api/agent-consents/${encodeURIComponent(id)}`, {
      method: 'POST',
      body: JSON.stringify({allow}),
    }));

  const load = async (): Promise<void> => {
    documentTitle('Agent access');
    mountStandaloneCard(root, signedOutCard(opts.deployment, skeleton('panel', 'Loading connection request…')));
    let details: AgentConsentDetails;
    try {
      details = await readConsent(route.consentId);
    } catch (err) {
      if (sessionChanged(err)) return;
      if (err instanceof ApiError && err.status === 401) return;
      const mapped = consentErrorCodeFor(err);
      if (mapped !== 'unavailable') {
        renderConsentError(root, mapped, opts);
        return;
      }
      clearAuthorizeRequest(opts.storage);
      const heading = el('h1', {tabindex: -1}, 'Connection request unavailable');
      const back = button('Back to the app', () => opts.onBack(), 'secondary');
      const card = signedOutCard(
        opts.deployment,
        heading,
        unavailableNote('this connection request', err, {retry: () => void load(), what: 'this connection request'}),
        el('div', {class: 'agent-consent-back'}, back),
      );
      mountStandaloneCard(root, card);
      heading.focus();
      return;
    }

    const titleText = `Allow ${details.client_name} to read your data?`;
    documentTitle(titleText);
    const title = el('h1', {tabindex: -1}, titleText);
    const agentValue = el(
      'dd',
      {class: 'agent-consent-value'},
      el('span', {class: 'agent-name'}, details.client_name),
      details.client_host ? el('small', {class: 'muted'}, `from ${details.client_host}`) : null,
    );
    const returnsValue = details.redirect_loopback
      ? `${details.redirect_host} (this device)`
      : details.redirect_host;
    const facts = el(
      'dl',
      {class: 'agent-consent-facts'},
      el('dt', {}, 'Agent'),
      agentValue,
      el('dt', {}, 'Returns to'),
      el('dd', {class: 'agent-consent-value'}, returnsValue),
      el('dt', {}, 'Access'),
      el('dd', {class: 'agent-consent-value'}, consentScopeWords(details.scopes)),
      el('dt', {}, 'Department'),
      el('dd', {class: 'agent-consent-value'}, details.department_name),
      el('dt', {}, 'As'),
      el('dd', {class: 'agent-consent-value'}, details.display_name),
    );
    const loopbackWarning = details.redirect_loopback
      ? note('This agent receives access on this device. Allow only if you started it here.', 'warning')
      : null;

    let submitting = false;
    const errorSlot = el('div', {class: 'agent-consent-error'});
    const decide = async (allow: boolean) => {
      if (submitting) return;
      submitting = true;
      denyBtn.disabled = true;
      allowBtn.disabled = true;
      errorSlot.replaceChildren();
      if (!allow) clearAuthorizeRequest(opts.storage);
      try {
        const result = await decideConsent(route.consentId, allow);
        clearAuthorizeRequest(opts.storage);
        navigateTo(result.redirect_to);
      } catch (err) {
        if (sessionChanged(err)) return;
        if (err instanceof ApiError && err.status === 401) return;
        const mapped = consentErrorCodeFor(err);
        if (mapped !== 'unavailable') {
          renderConsentError(root, mapped, opts);
          return;
        }
        submitting = false;
        denyBtn.disabled = false;
        allowBtn.disabled = false;
        clearAuthorizeRequest(opts.storage);
        errorSlot.replaceChildren(note((err as Error).message, 'error', err));
      }
    };

    // Equal weight, same style/size/width, Deny first in DOM & focus order, neither primary.
    const denyBtn = el('button', {type: 'button', class: 'button secondary'}, 'Deny') as HTMLButtonElement;
    const allowBtn = el('button', {type: 'button', class: 'button secondary'}, 'Allow') as HTMLButtonElement;
    denyBtn.addEventListener('click', () => { void decide(false); });
    allowBtn.addEventListener('click', () => { void decide(true); });
    const actions = el('div', {class: 'agent-consent-actions'}, denyBtn, allowBtn);

    const card = signedOutCard(opts.deployment, title, facts, loopbackWarning, errorSlot, actions);
    mountStandaloneCard(root, card);
    title.focus();
  };

  await load();
}
