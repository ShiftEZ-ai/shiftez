/** Phone Home keeps a bounded projection of the signed-in person's published duties.
 *  The rota. prefix also puts it under forgetDeviceMemory on sign-out and account changes. */
import {ApiError, hasSessionCookie} from './api.js';
import {rememberedAccount} from './account_memory.js';
import {
  bidi, bootEmblem, button, el, emptyLine, formatDay, formatDutySpan, formatTime, icon, legend, toLocal,
} from './dom.js';
import {OFFLINE_DUTIES_TTL_HOURS_LIMITS} from './generated.js';
import {dutyPlaceWords} from './session_place.js';
import type {Me, Row} from './types.js';

export const OFFLINE_DUTIES_KEY = 'rota.offline.duties.v1';
export const OFFLINE_DUTIES_VERSION = 1 as const;
export const OFFLINE_DUTIES_MAX_ITEMS = 12;
const HOUR_MS = 3_600_000;

export interface OfflineDuty {
  id: string;
  start: string;
  end: string;
  place: string;
  label: string;
  team_lead?: true;
  overtime?: true;
}

export interface OfflineDutiesSnapshot {
  v: typeof OFFLINE_DUTIES_VERSION;
  snapshot_id?: string; // Older v1 copies have no ID.
  organisation_id: string;
  department_id: string;
  department_name: string;
  identity_id: string;
  person_id: string;
  timezone: string;
  synced_at: string;
  expires_at: string;
  duties: OfflineDuty[];
}

export interface OfflineDutiesScreenOptions {
  retry: () => void;
  onClear: () => void;
  nowMs?: number;
}

/** Validated IANA time zone name, falling back to UTC if a stored or missing zone cannot be formatted. */
function safeZone(zone: unknown): string {
  const candidate = typeof zone === 'string' && zone.trim() ? zone.trim() : 'UTC';
  try {
    new Intl.DateTimeFormat('en-GB', {timeZone: candidate});
    return candidate;
  } catch {
    return 'UTC';
  }
}

/** Department's configured offline copy lifetime in hours (0 disables saving and clears any stored copy). */
export function offlineDutiesTtlHours(me: Me | null | undefined): number {
  const raw = me?.department?.offline_duties_ttl_hours;
  const {minimum, maximum} = OFFLINE_DUTIES_TTL_HOURS_LIMITS;
  return typeof raw === 'number' && Number.isInteger(raw) && raw >= minimum && raw <= maximum ? raw : 0;
}

// Invalidate calendar reads already in flight, including those in other tabs.
let generation = 0;
export const offlineDutiesGeneration = () => generation;
const deviceOwner = (identity: string) => hasSessionCookie() && rememberedAccount()?.identity === identity;
let expiryTimer: number | undefined;
let activeView: {stop: () => void; dismiss: () => void; refresh: (snapshot: OfflineDutiesSnapshot) => void} | undefined;

function invalidate() {
  generation++;
  window.clearTimeout(expiryTimer);
  activeView?.dismiss();
}

// Only a fresh save gets a new ID. Pruning and TTL changes keep the original
// one, even when the clock moves backwards or another tab rewrites the copy.
const CLEAR_KEY = OFFLINE_DUTIES_KEY + '.cleared-through';
const UNKNOWN_COPY = '*';
let lastWrittenId: string | undefined;
let clearedId: string | null | undefined; // undefined until session storage is readable

if (typeof window !== 'undefined') window.addEventListener('storage', event => {
  if (event.key === null || event.key === OFFLINE_DUTIES_KEY) {
    lastWrittenId = undefined;
    invalidate();
  }
});

function snapshotId(value: unknown): string | undefined {
  return typeof value === 'string' && /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value)
    ? value : undefined;
}

function pendingClear() {
  if (clearedId === undefined) {
    try {
      const marker = sessionStorage.getItem(CLEAR_KEY);
      clearedId = marker === null ? null : snapshotId(marker) ?? UNKNOWN_COPY;
    } catch {
      // Retry on the next read. Until then, only policy reconciliation can use the copy.
    }
  }
  return clearedId;
}

function rememberClear(id: string | null) {
  if (id === null && clearedId === null) return;
  clearedId = id;
  try {
    if (id === null) sessionStorage.removeItem(CLEAR_KEY);
    else sessionStorage.setItem(CLEAR_KEY, id);
  } catch {
    // Without session storage the decision survives only in this document.
  }
}

function remainingCopy() {
  let raw: string | null;
  try {
    raw = localStorage.getItem(OFFLINE_DUTIES_KEY);
  } catch {
    return lastWrittenId ?? UNKNOWN_COPY;
  }
  if (!raw) return null;
  try {
    return snapshotId(JSON.parse(raw)?.snapshot_id) ?? UNKNOWN_COPY;
  } catch {
    return UNKNOWN_COPY;
  }
}

export function clearOfflineDuties(): void {
  let remaining: string | null = null;
  try {
    localStorage.removeItem(OFFLINE_DUTIES_KEY);
  } catch {
    try {
      localStorage.setItem(OFFLINE_DUTIES_KEY, '');
    } catch {
      remaining = remainingCopy();
    }
  }
  lastWrittenId = undefined;
  rememberClear(remaining);
  invalidate();
}

/** True only when a start-up read failed to reach the server (offline / network / timeout), never on 401/403 or 5xx. */
export function isOfflineReachFailure(error: unknown): boolean {
  return error instanceof ApiError
    && error.status === 0
    && ['READ_UNAVAILABLE', 'READ_TIMEOUT', 'NETWORK_OFFLINE'].includes(error.code);
}

const dutyPlaceOf = (row: Row): string =>
  dutyPlaceWords(
    Array.isArray(row.services) ? (row.services as Row[]).map(s => String(s?.name || '')) : [],
    row.location_name ? String(row.location_name) : '',
  ) || String(row.label || '');

/** Save a minimal, privacy-stripped copy of ONLY the signed-in person's own upcoming published duties. */
export function saveOfflineDuties(
  me: Me | null | undefined,
  rows: readonly Row[],
  nowMs = Date.now(),
): OfflineDutiesSnapshot | null {
  const ttlHours = offlineDutiesTtlHours(me);
  const personId = typeof me?.person_id === 'string' ? me.person_id : '';
  const identityId = typeof me?.identity_id === 'string' ? me.identity_id : '';
  const departmentId = typeof me?.department?.id === 'string' ? me.department.id : '';
  const organisationId = typeof me?.organisation?.id === 'string' ? me.organisation.id : '';
  if (!personId || !identityId || !departmentId || !organisationId || ttlHours <= 0) {
    clearOfflineDuties();
    return null;
  }
  if (!deviceOwner(identityId)) return null;
  const seen = new Set<string>();
  const cleaned: OfflineDuty[] = [];
  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    if (row.kind !== 'duty' || row.person_id !== personId || row.cancelled) continue;
    if (row.state !== 'published' || row.closed) continue;
    if (row.organisation_id != null && row.organisation_id !== organisationId) continue;
    if (row.department_id != null && row.department_id !== departmentId) continue;
    if (row.identity_id != null && row.identity_id !== identityId) continue;
    if (typeof row.start !== 'string' || typeof row.end !== 'string') continue;
    const startMs = Date.parse(row.start);
    const endMs = Date.parse(row.end);
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs || endMs <= nowMs) continue;
    const id = typeof row.id === 'string' && row.id ? row.id : `${row.start}|${row.end}`;
    if (seen.has(id)) continue;
    seen.add(id);
    const place = dutyPlaceOf(row).trim();
    const label = typeof row.label === 'string' ? row.label.trim() : '';
    const item: OfflineDuty = {
      id,
      start: row.start,
      end: row.end,
      place: place || label || 'Duty',
      label,
    };
    if (row.team_lead === true) item.team_lead = true;
    if (row.overtime === true) item.overtime = true;
    cleaned.push(item);
  }
  cleaned.sort((a, b) => Date.parse(a.start) - Date.parse(b.start) || Date.parse(a.end) - Date.parse(b.end) || a.id.localeCompare(b.id));
  const snapshot: OfflineDutiesSnapshot = {
    v: OFFLINE_DUTIES_VERSION,
    snapshot_id: globalThis.crypto?.randomUUID?.(),
    organisation_id: organisationId,
    department_id: departmentId,
    department_name: typeof me?.department?.name === 'string' ? me.department.name.trim() : '',
    identity_id: identityId,
    person_id: personId,
    timezone: safeZone(me?.organisation?.timezone),
    synced_at: new Date(nowMs).toISOString(),
    expires_at: new Date(nowMs + ttlHours * HOUR_MS).toISOString(),
    duties: cleaned.slice(0, OFFLINE_DUTIES_MAX_ITEMS),
  };
  const saved = storeSnapshot(snapshot, nowMs);
  if (saved) rememberClear(null);
  return saved;
}

function armExpiry(snapshot: OfflineDutiesSnapshot, nowMs: number) {
  window.clearTimeout(expiryTimer);
  // A phone may stay on this view through a duty or the whole retention period.
  const boundaries = snapshot.duties.flatMap(d => [Date.parse(d.start), Date.parse(d.end)]);
  const deadline = Math.min(Date.parse(snapshot.expires_at), ...boundaries.filter(t => t > nowMs));
  expiryTimer = window.setTimeout(refreshOfflineDuties, deadline - nowMs);
}

function refreshOfflineDuties() {
  // Read again so an older tab cannot delete a newer copy.
  const snapshot = readOfflineDuties();
  if (snapshot) activeView?.refresh(snapshot);
  else activeView?.dismiss();
}

function storeSnapshot(snapshot: OfflineDutiesSnapshot, nowMs: number) {
  try {
    localStorage.setItem(OFFLINE_DUTIES_KEY, JSON.stringify(snapshot));
    lastWrittenId = snapshot.snapshot_id;
    armExpiry(snapshot, nowMs);
    return snapshot;
  } catch {
    // A full store must not leave an older or longer-lived copy behind.
    clearOfflineDuties();
    return null;
  }
}

function readRawSnapshot(reconciling: boolean): OfflineDutiesSnapshot | null {
  let raw: string | null = null;
  try {
    raw = localStorage.getItem(OFFLINE_DUTIES_KEY);
  } catch {
    // An unreadable copy cannot be checked against the current department or TTL.
    if (reconciling) clearOfflineDuties();
    return null;
  }
  if (!raw) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    clearOfflineDuties();
    return null;
  }
  if (!parsed || typeof parsed !== 'object') {
    clearOfflineDuties();
    return null;
  }
  const s = parsed as Record<string, unknown>;
  const reqString = (v: unknown): v is string => typeof v === 'string' && v.length > 0;
  if (s.v !== OFFLINE_DUTIES_VERSION
      || !reqString(s.organisation_id)
      || !reqString(s.department_id)
      || !reqString(s.identity_id)
      || !reqString(s.person_id)
      || !reqString(s.synced_at)
      || !reqString(s.expires_at)
      || !Array.isArray(s.duties) || s.duties.length > OFFLINE_DUTIES_MAX_ITEMS) {
    clearOfflineDuties();
    return null;
  }
  const duties: OfflineDuty[] = [];
  for (const item of s.duties) {
    if (!item || typeof item !== 'object') {
      clearOfflineDuties();
      return null;
    }
    const d = item as Record<string, unknown>;
    if (!reqString(d.id) || !reqString(d.start) || !reqString(d.end) || typeof d.place !== 'string' || typeof d.label !== 'string') {
      clearOfflineDuties();
      return null;
    }
    const startMs = Date.parse(d.start);
    const endMs = Date.parse(d.end);
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs) {
      clearOfflineDuties();
      return null;
    }
    const clean: OfflineDuty = {id: d.id, start: d.start, end: d.end, place: d.place, label: d.label};
    if (d.team_lead === true) clean.team_lead = true;
    if (d.overtime === true) clean.overtime = true;
    duties.push(clean);
  }
  return {
    v: OFFLINE_DUTIES_VERSION,
    snapshot_id: snapshotId(s.snapshot_id),
    organisation_id: s.organisation_id,
    department_id: s.department_id,
    department_name: typeof s.department_name === 'string' ? s.department_name : '',
    identity_id: s.identity_id,
    person_id: s.person_id,
    timezone: safeZone(s.timezone),
    synced_at: s.synced_at,
    expires_at: s.expires_at,
    duties,
  };
}

/** Read and validate the local offline copy; removes and returns null if missing, malformed, or past `expires_at`. */
export function readOfflineDuties(nowMs = Date.now()): OfflineDutiesSnapshot | null {
  return checkedSnapshot(nowMs, false);
}

function checkedSnapshot(nowMs: number, reconciling: boolean): OfflineDutiesSnapshot | null {
  const snap = readRawSnapshot(reconciling);
  if (!snap) return null;
  const syncedMs = Date.parse(snap.synced_at);
  const expiresMs = Date.parse(snap.expires_at);
  const blocked = pendingClear();
  if (!deviceOwner(snap.identity_id) || !Number.isFinite(syncedMs) || !Number.isFinite(expiresMs)
      || (blocked != null && (blocked === UNKNOWN_COPY || !snap.snapshot_id || snap.snapshot_id === blocked))
      || syncedMs > nowMs || expiresMs - syncedMs > OFFLINE_DUTIES_TTL_HOURS_LIMITS.maximum * HOUR_MS
      || nowMs >= expiresMs) {
    clearOfflineDuties();
    return null;
  }
  if (blocked === undefined && !reconciling) return null;
  const upcomingDuties = snap.duties.filter(d => Date.parse(d.end) > nowMs);
  if (upcomingDuties.length !== snap.duties.length) return storeSnapshot({...snap, duties: upcomingDuties}, nowMs);
  armExpiry(snap, nowMs);
  return snap;
}

/** Align any stored copy with the currently signed-in account, tenant, and department TTL (clears on mismatch or TTL=0). */
export function reconcileOfflineDuties(me: Me | null | undefined, nowMs = Date.now()): void {
  activeView?.stop();
  const ttlHours = offlineDutiesTtlHours(me);
  if (!me?.person_id || ttlHours <= 0) {
    clearOfflineDuties();
    return;
  }
  const snap = checkedSnapshot(nowMs, true);
  if (!snap) return;
  if (snap.organisation_id !== String(me.organisation?.id || '')
      || snap.department_id !== String(me.department?.id || '')
      || snap.identity_id !== String(me.identity_id || '')
      || snap.person_id !== String(me.person_id || '')) {
    clearOfflineDuties();
    return;
  }
  const syncedMs = Date.parse(snap.synced_at);
  const storedExpiresMs = Date.parse(snap.expires_at);
  const cappedExpiresMs = Math.min(storedExpiresMs, syncedMs + ttlHours * HOUR_MS);
  if (nowMs >= cappedExpiresMs) clearOfflineDuties();
  else if (cappedExpiresMs < storedExpiresMs) {
    storeSnapshot({...snap, expires_at: new Date(cappedExpiresMs).toISOString()}, nowMs);
  }
}

/** Plain-language last-synced timestamp in the saved department timezone. */
export function formatSyncedAt(syncedAt: string, zone: string, nowMs = Date.now()): string {
  const z = safeZone(zone);
  const syncedDay = toLocal(syncedAt, z).slice(0, 10);
  const today = toLocal(new Date(nowMs).toISOString(), z).slice(0, 10);
  const time = formatTime(syncedAt, z);
  return syncedDay === today ? `today at ${time}` : `${formatDay(syncedAt, z)} at ${time}`;
}

/** Read-only offline restart view showing the signed-in person's own upcoming duties and last sync time. */
export function offlineDutiesScreen(
  snapshot: OfflineDutiesSnapshot,
  options: OfflineDutiesScreenOptions,
): {root: HTMLElement; retryButton: HTMLButtonElement; clearButton: HTMLButtonElement} {
  activeView?.stop();
  const nowMs = options.nowMs ?? Date.now();
  const zone = safeZone(snapshot.timezone);
  const today = toLocal(new Date(nowMs).toISOString(), zone).slice(0, 10);
  const synced = formatSyncedAt(snapshot.synced_at, zone, nowMs);
  const upcoming = snapshot.duties.filter(d => Date.parse(d.end) > nowMs);
  const next = upcoming[0];
  const rest = upcoming.slice(1);

  const detail = (d: OfflineDuty) => bidi(d.label && d.label !== d.place ? d.place + ' · ' + d.label : d.place);
  const head = el('header', {class: 'offline-duties-head'},
    bootEmblem(),
    el('div', {class: 'offline-duties-title'},
      el('h1', {}, 'My upcoming duties'),
      snapshot.department_name ? el('p', {class: 'muted offline-duties-dept'}, bidi(snapshot.department_name)) : null));

  const banner = el('div', {class: 'notice warning offline-duties-banner', role: 'status', 'data-offline-sync': snapshot.synced_at},
    icon('clock'),
    el('span', {}, `Offline · Last synced ${synced}`));

  const sections: HTMLElement[] = [];
  if (next) {
    const heroKey = legend('Tags');
    const days = Math.round((Date.parse(toLocal(next.start, zone).slice(0, 10)) - Date.parse(today)) / 864e5);
    const when = Date.parse(next.start) <= nowMs
      ? 'On duty now'
      : `Next duty · ${days === 0 ? 'today' : days === 1 ? 'tomorrow' : `in ${days} days`}`;
    const span = formatDutySpan(next.start, next.end, zone, {weekday: true, sameDaySep: ' · '});
    sections.push(el('section', {class: 'panel home-hero offline-duties-hero', 'aria-labelledby': 'offline-hero-title'},
      el('small', {class: 'home-hero-when'}, when),
      el('h2', {id: 'offline-hero-title'}, span),
      el('p', {}, detail(next), next.team_lead ? heroKey.tag('lead') : null, next.overtime ? heroKey.tag('ot') : null),
      heroKey.root));
  }

  if (rest.length) {
    const listKey = legend('Tags');
    sections.push(el('section', {class: 'panel home-card offline-duties-card', 'aria-labelledby': 'offline-coming-up-title'},
      el('div', {class: 'home-head'}, el('h2', {id: 'offline-coming-up-title'}, 'Coming up')),
      el('ul', {class: 'home-duty-list'}, ...rest.map(d => {
        return el('li', {},
          el('span', {class: 'offline-duty-span'}, formatDutySpan(d.start, d.end, zone, {weekday: true, viewerZone: null})),
          el('span', {class: 'home-clinic'}, detail(d)),
          d.team_lead ? listKey.tag('lead') : null,
          d.overtime ? listKey.tag('ot') : null);
      })),
      listKey.root));
  } else if (!next) {
    sections.push(el('section', {class: 'panel home-card offline-duties-card', 'aria-labelledby': 'offline-empty-title'},
      el('div', {class: 'home-head'}, el('h2', {id: 'offline-empty-title'}, 'Coming up')),
      emptyLine('No upcoming duties in this saved copy.', null, 'home-none')));
  }

  const retryButton = button('Retry connection', retry, 'primary');
  const clearButton = button('Remove saved copy', clearOfflineDuties, 'secondary');
  const actions = el('div', {class: 'actions offline-duties-actions'}, retryButton, clearButton);

  const main = el('main', {id: 'main', class: 'offline-duties', tabindex: -1, 'data-offline-duties': '1'},
    head, banner, ...sections, actions);
  // A tab can sleep through a deadline or a sign-out in a different tab.
  const events = new AbortController();
  const stop = () => {
    events.abort();
    activeView = undefined;
  };
  function retry() {
    if (main.isConnected) options.retry();
  }
  const dismiss = () => {
    stop();
    if (main.isConnected) options.onClear();
  };
  activeView = {stop, dismiss, refresh: current => {
    if (!main.isConnected) return stop();
    if (current.identity_id !== snapshot.identity_id || current.organisation_id !== snapshot.organisation_id
        || current.department_id !== snapshot.department_id || current.person_id !== snapshot.person_id) return dismiss();
    const focused = document.activeElement;
    const view = offlineDutiesScreen(current, options);
    main.replaceWith(view.root);
    if (focused === retryButton) view.retryButton.focus();
    if (focused === clearButton) view.clearButton.focus();
  }};
  window.addEventListener('online', retry, {once: true, signal: events.signal});
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refreshOfflineDuties();
  }, {signal: events.signal});
  return {root: main, retryButton, clearButton};
}
