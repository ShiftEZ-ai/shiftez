/** Desktop-only Developer Console. Credential material is shown once by the API and is never kept in a row. */
import {
  alive, armed, badge, button, dateUnits, el, emptyLine, field, formButton, formDialog,
  formatDate, formatTime, note, notify, sectionHead, select,
  table, unavailableNote, type Child,
} from './dom.js';
import {get, readOutcome, request, type ReadOutcome} from './api.js';
import {skeleton} from './loading.js';
import {dockPanel} from './side_panel.js';
import {renderPager} from './table_view.js';

type Row = Record<string, any>;
type Page<T> = {items?: T[]; rows?: T[]; data?: T[]; total?: number; has_more?: boolean; next_cursor?: string | null; cursor?: string | null};

const CREDENTIALS = '/api/developer/credentials';
const OAUTH_CLIENTS = '/api/developer/oauth-clients';
const WEBHOOK_EVENTS = '/api/webhooks/events';
const WEBHOOK_ENDPOINTS = '/api/webhooks/endpoints';
const WEBHOOK_SUBSCRIPTIONS = '/api/webhooks/subscriptions';
const WEBHOOK_DELIVERIES = '/api/webhooks/deliveries';
const AGENT_CALLS = '/api/agent-calls';

const itemsOf = <T>(value: Page<T> | T[] | null | undefined): T[] => Array.isArray(value)
  ? value : (value?.items || value?.rows || value?.data || []);
const text = (value: unknown, fallback = '—') => {
  const result = String(value ?? '').trim();
  return result || fallback;
};
const stamp = (value: unknown, zone: string): Child => {
  if (!value) return el('span', {class: 'muted'}, 'Not recorded');
  const iso = String(value);
  return el('span', {}, dateUnits([formatDate(iso, zone)]), el('small', {class: 'muted'}, ' ' + formatTime(iso, zone)));
};
const copyRow = (label: string, value: string): HTMLElement => {
  const input = el('input', {type: 'text', value, readonly: true, class: 'mono', 'aria-label': label});
  input.addEventListener('focus', () => input.select());
  const copy = button(`Copy ${label.toLowerCase()}`, async () => {
    try { await navigator.clipboard.writeText(value); notify(`${label} copied.`); }
    catch { input.select(); notify('Press Ctrl+C to copy the selected value.', 'info'); }
  }, 'secondary small');
  return el('div', {class: 'field span-2', 'data-private': ''}, el('span', {class: 'pick-label', 'aria-hidden': 'true'}, label), input, copy);
};
const secretPanel = (title: string, secret: string, detail: string) => dockPanel({key:'developer-secret', title, sub: detail, width: 560, build: ({body, close}) => {
    body.append(copyRow('Secret', secret), note('This secret is shown once. Store it in your secret manager before closing this panel.', 'warning'),
      el('div', {class: 'form-footer'}, button('Done', close, 'primary')));
  },
});
const unavailable = (what: string, outcome: Extract<ReadOutcome<unknown>, {status: 'unavailable'}>, retry: () => void): HTMLElement =>
  unavailableNote(what, outcome.error, {retry, what});
const safeAction = (run: () => Promise<void>) => async () => {
  try { await run(); } catch (error) { throw error; }
};

function credentialSection(zone: string): HTMLElement {
  const body = el('div'), panel = el('section', {class: 'panel developer-credentials'}, sectionHead('API keys and service tokens', 'Create credentials for integrations. Secrets are shown once.'), body);
  const refresh = async () => {
    body.replaceChildren(skeleton('table', 'Loading credentials…'));
    const outcome = await readOutcome(() => get<Page<Row>>(CREDENTIALS), data => itemsOf(data).length === 0);
    if (!alive(panel)) return;
    if (outcome.status === 'unavailable') { body.replaceChildren(unavailable('Credentials', outcome, () => void refresh())); return; }
    const rows = itemsOf(outcome.data);
    const add = formButton('Create credential', () => formDialog('Create credential', 'Choose a name, type and scopes.', form => {
      const name = field('Name', 'text', '', {required: true, maxLength: 160});
      const kind = select('Type', [{value: 'api_key', label: 'API key'}, {value: 'service_token', label: 'Service token'}], 'api_key');
      const scopes = field('Scopes', 'text', '', {required: true, placeholder: 'schedule.read, people.read', maxLength: 1000});
      form.append(name.wrap, kind.wrap, scopes.wrap);
      return async () => {
        const result = await request<Row>(CREDENTIALS, {method: 'POST', body: JSON.stringify({name: name.input.value.trim(), kind: kind.input.value, scopes: scopes.input.value.split(',').map(v => v.trim()).filter(Boolean)})});
        if (result.secret) secretPanel('Save this credential secret', String(result.secret), 'Copy it now. The secret cannot be retrieved later.');
        notify(`${name.input.value.trim()} created.`); await refresh();
      };
    }, 'Create'), 'primary');
    const tableRows = rows.map(row => [
      el('span', {}, el('strong', {}, text(row.name)), row.active === false ? badge('Revoked', 'neutral') : badge(text(row.kind, 'Credential'), 'ok')),
      el('span', {class: 'mono'}, Array.isArray(row.scopes) ? row.scopes.join(', ') : text(row.scopes)),
      stamp(row.created_at, zone), stamp(row.last_used_at, zone),
      el('div', {class: 'actions'},
        row.active === false ? null : button('Rotate', safeAction(async () => {
          const result = await request<Row>(`${CREDENTIALS}/${encodeURIComponent(String(row.id))}/rotate`, {method: 'POST'});
          if (result.secret) secretPanel('Save the rotated secret', String(result.secret), 'The previous secret is no longer accepted.');
          notify(`${text(row.name)} rotated.`); await refresh();
        }), 'secondary small'),
        row.active === false ? null : armed(button('Revoke', safeAction(async () => {
          await request(`${CREDENTIALS}/${encodeURIComponent(String(row.id))}`, {method: 'DELETE'});
          notify(`${text(row.name)} revoked.`); await refresh();
        }), 'danger small'), 'Revoke credential?')),
    ]);
    body.replaceChildren(rows.length ? table(['Credential', 'Scopes', 'Created', 'Last used', ''], tableRows) : emptyLine('No API keys or service tokens.'),
      el('div', {class: 'form-footer'}, add));
  };
  void refresh();
  return panel;
}

function oauthSection(): HTMLElement {
  const body = el('div'), panel = el('section', {class: 'panel developer-oauth'}, sectionHead('OAuth2 clients', 'Registered clients can request user consent through the OAuth2 flow.'), body);
  const refresh = async () => {
    body.replaceChildren(skeleton('table', 'Loading OAuth2 clients…'));
    const outcome = await readOutcome(() => get<Page<Row>>(OAUTH_CLIENTS), data => itemsOf(data).length === 0);
    if (!alive(panel)) return;
    if (outcome.status === 'unavailable') { body.replaceChildren(unavailable('OAuth2 clients', outcome, () => void refresh())); return; }
    const rows = itemsOf(outcome.data);
    const add = formButton('Register client', () => formDialog('Register OAuth2 client', 'Client secrets are shown once.', form => {
      const name = field('Name', 'text', '', {required: true, maxLength: 160});
      const redirect = field('Redirect URI', 'url', '', {required: true, maxLength: 2000, placeholder: 'https://example.test/callback'});
      const scopes = field('Allowed scopes', 'text', 'employee.read', {required: true, maxLength: 1000});
      form.append(name.wrap, redirect.wrap, scopes.wrap);
      return async () => {
        const result = await request<Row>(OAUTH_CLIENTS, {method: 'POST', body: JSON.stringify({name: name.input.value.trim(), redirect_uris: [redirect.input.value.trim()], scopes: scopes.input.value.split(',').map(v => v.trim()).filter(Boolean)})});
        if (result.client_secret || result.secret) secretPanel('Save the client secret', String(result.client_secret || result.secret), 'The client secret cannot be recovered later.');
        notify(`${name.input.value.trim()} registered.`); await refresh();
      };
    }, 'Register'), 'primary');
    const tableRows = rows.map(row => [el('span', {}, el('strong', {}, text(row.name || row.client_name)), row.active === false ? badge('Revoked', 'neutral') : null),
      el('span', {class: 'mono'}, text((row.redirect_uris || [row.redirect_uri]).join?.(', ') || row.redirect_uri)),
      el('span', {class: 'mono'}, Array.isArray(row.scopes) ? row.scopes.join(', ') : text(row.scopes)), stamp(row.created_at, 'UTC'),
      row.active === false ? null : armed(button('Revoke', safeAction(async () => { await request(`${OAUTH_CLIENTS}/${encodeURIComponent(String(row.id))}`, {method: 'DELETE'}); notify('OAuth2 client revoked.'); await refresh(); }), 'danger small'), 'Revoke client?')]);
    body.replaceChildren(rows.length ? table(['Client', 'Redirect URI', 'Scopes', 'Created', ''], tableRows) : emptyLine('No OAuth2 clients.'), el('div', {class: 'form-footer'}, add));
  };
  void refresh();
  return panel;
}

function webhookSection(zone: string): HTMLElement {
  const body = el('div'), panel = el('section', {class: 'panel developer-webhooks'}, sectionHead('Outbound webhooks', 'HTTPS endpoints receive signed, versioned events.'), body);
  const refresh = async () => {
    body.replaceChildren(skeleton('table', 'Loading webhooks…'));
    const [endpoints, subscriptions, events] = await Promise.all([
      readOutcome(() => get<Page<Row>>(WEBHOOK_ENDPOINTS), data => itemsOf(data).length === 0),
      readOutcome(() => get<Page<Row>>(WEBHOOK_SUBSCRIPTIONS), data => itemsOf(data).length === 0),
      readOutcome(() => get<{events?: Row[]}>(WEBHOOK_EVENTS), data => !data.events?.length),
    ]);
    if (!alive(panel)) return;
    if (endpoints.status === 'unavailable') { body.replaceChildren(unavailable('Outbound webhooks', endpoints, () => void refresh())); return; }
    const rows = itemsOf(endpoints.data), subs = subscriptions.status === 'unavailable' ? [] : itemsOf(subscriptions.data);
    const eventRows = events.status === 'unavailable' ? [] : (events.data.events || []);
    const add = formButton('Add endpoint', () => formDialog('Add webhook endpoint', 'The signing secret is shown once.', form => {
      const name = field('Name', 'text', '', {required: true, maxLength: 160});
      const url = field('HTTPS URL', 'url', '', {required: true, maxLength: 2000, placeholder: 'https://example.test/hooks/shiftez'});
      form.append(name.wrap, url.wrap);
      return async () => {
        const result = await request<Row>(WEBHOOK_ENDPOINTS, {method: 'POST', body: JSON.stringify({name: name.input.value.trim(), url: url.input.value.trim()})});
        if (result.secret) secretPanel('Save the webhook signing secret', String(result.secret), 'The signing secret is shown once and is used for X-ShiftEZ-Signature.');
        notify(`${name.input.value.trim()} added.`); await refresh();
      };
    }, 'Add endpoint'), 'primary');
    const endpointTable = rows.length ? table(['Endpoint', 'URL', 'Status', 'Created', ''], rows.map(row => [
      el('span', {}, el('strong', {}, text(row.name)), row.active === false ? badge('Off', 'neutral') : badge('On', 'ok')),
      el('span', {class: 'mono'}, text(row.url)), stamp(row.created_at, zone), text(row.active === false ? 'Inactive' : 'Active'),
      el('div', {class: 'actions'}, row.active === false ? null : button('Test ping', safeAction(async () => { await request(`${WEBHOOK_ENDPOINTS}/${encodeURIComponent(String(row.id))}/test`, {method: 'POST'}); notify('Test ping sent.'); }), 'secondary small'),
        row.active === false ? null : button('Rotate secret', safeAction(async () => { const result = await request<Row>(`${WEBHOOK_ENDPOINTS}/${encodeURIComponent(String(row.id))}/rotate`, {method: 'POST'}); if (result.secret) secretPanel('Save the rotated signing secret', String(result.secret), 'The previous secret remains valid only during the server grace period.'); notify('Signing secret rotated.'); await refresh(); }), 'secondary small'),
        row.active === false ? null : armed(button('Revoke', safeAction(async () => { await request(`${WEBHOOK_ENDPOINTS}/${encodeURIComponent(String(row.id))}`, {method: 'DELETE'}); notify('Webhook endpoint revoked.'); await refresh(); }), 'danger small'), 'Revoke endpoint?')),
    ])) : emptyLine('No webhook endpoints.');
    const subscriptionRows = subs.length ? table(['Event', 'Endpoint', 'Version', 'Status', ''], subs.map(row => [text(row.event_type), text(rows.find(endpoint => endpoint.id === row.endpoint_id)?.name, row.endpoint_id), text(row.event_version), row.active === false ? badge('Off', 'neutral') : badge('On', 'ok'), armed(button('Remove', safeAction(async () => { await request(`${WEBHOOK_SUBSCRIPTIONS}/${encodeURIComponent(String(row.id))}`, {method: 'DELETE'}); notify('Subscription removed.'); await refresh(); }), 'danger small'), 'Remove subscription?')])) : emptyLine('No event subscriptions.');
    const addSubscription = formButton('Subscribe to event', () => formDialog('Subscribe to webhook event', '', form => {
      const endpoint = select('Endpoint', rows.filter(row => row.active !== false).map(row => ({value: String(row.id), label: text(row.name)})), String(rows.find(row => row.active !== false)?.id || ''));
      const event = select('Event', eventRows.map(row => ({value: String(row.type), label: `${text(row.type)} · v${text(row.version, '1')}`})), String(eventRows[0]?.type || 'rota.published'));
      form.append(endpoint.wrap, event.wrap);
      return async () => { const known = eventRows.find(row => String(row.type) === event.input.value); await request(WEBHOOK_SUBSCRIPTIONS, {method: 'POST', body: JSON.stringify({endpoint_id: endpoint.input.value, event_type: event.input.value, event_version: Number(known?.version || 1)})}); notify('Webhook subscription added.'); await refresh(); };
    }, 'Subscribe'), 'secondary');
    body.replaceChildren(endpointTable, el('div', {class: 'form-footer'}, add), sectionHead('Subscriptions', ''), subscriptionRows, el('div', {class: 'form-footer'}, addSubscription));
  };
  void refresh();
  return panel;
}

function deliverySection(zone: string): HTMLElement {
  const body = el('div'), panel = el('section', {class: 'panel developer-deliveries'}, sectionHead('Webhook delivery log', 'Review delivery status and replay queued events.'), body);
  let cursor = '', offset = 0;
  const load = async () => {
    body.replaceChildren(skeleton('table', 'Loading delivery log…'));
    const suffix = cursor ? `&cursor=${encodeURIComponent(cursor)}` : `&offset=${offset}`;
    const outcome = await readOutcome(() => get<Page<Row>>(`${WEBHOOK_DELIVERIES}?limit=50${suffix}`), data => itemsOf(data).length === 0);
    if (!alive(panel)) return;
    if (outcome.status === 'unavailable') { body.replaceChildren(unavailable('Webhook delivery log', outcome, () => void load())); return; }
    const rows = itemsOf(outcome.data), next = outcome.data.next_cursor || null, hasNext = Boolean(next || outcome.data.has_more);
    const content = rows.length ? table(['Event', 'Endpoint', 'State', 'Attempts', 'Created', ''], rows.map(row => [text(row.event_type), text(row.endpoint_name || row.endpoint_id), badge(text(row.state), row.state === 'succeeded' ? 'ok' : row.state === 'queued' || row.state === 'retry' ? 'warn' : 'err'), text(row.attempts, '0'), stamp(row.created_at, zone), button('Replay', safeAction(async () => { await request(`${WEBHOOK_DELIVERIES}/${encodeURIComponent(String(row.id))}/replay`, {method: 'POST'}); notify('Delivery queued for replay.'); await load(); }), 'secondary small')])) : emptyLine('No webhook deliveries recorded.');
    const wrap = el('div', {}, content);
    if (offset > 0 || hasNext) { const pager = el('div', {class: 'dt-pager'}); wrap.append(pager); renderPager(pager, {show: true, status: rows.length ? `Showing ${offset + 1}–${offset + rows.length}` : 'No deliveries', hasPrevious: offset > 0, hasNext, prevLabel: 'Previous deliveries', nextLabel: 'Next deliveries', onPrevious: () => { offset = Math.max(0, offset - 50); cursor = ''; void load(); }, onNext: () => { offset += rows.length || 50; cursor = next || ''; void load(); }}); }
    body.replaceChildren(wrap);
  };
  void load();
  return panel;
}

function explorerSection(zone: string): HTMLElement {
  const body = el('div'), panel = el('section', {class: 'panel developer-explorer'}, sectionHead('API and agent call explorer', 'Inspect request outcomes without request or response bodies.'), body);
  let cursor = '', offset = 0;
  const load = async () => {
    body.replaceChildren(skeleton('table', 'Loading calls…'));
    const suffix = cursor ? `&cursor=${encodeURIComponent(cursor)}` : `&offset=${offset}`;
    const outcome = await readOutcome(() => get<Page<Row>>(`${AGENT_CALLS}?limit=50${suffix}`), data => itemsOf(data).length === 0);
    if (!alive(panel)) return;
    if (outcome.status === 'unavailable') { body.replaceChildren(unavailable('Call explorer', outcome, () => void load())); return; }
    const rows = itemsOf(outcome.data), next = outcome.data.next_cursor || null, hasNext = Boolean(next || outcome.data.has_more);
    const content = rows.length ? table(['Time', 'Client', 'Tool / route', 'Outcome', 'Reference'], rows.map(row => [stamp(row.created_at, zone), text(row.client_name || row.client_id), el('span', {class: 'mono'}, text(row.tool || row.route)), badge(text(row.outcome), row.outcome === 'OK' || row.outcome === 'success' ? 'ok' : 'warn'), el('span', {class: 'mono'}, text(row.correlation_id || row.request_id))])) : emptyLine('No API or agent calls recorded.');
    const wrap = el('div', {}, content);
    if (offset > 0 || hasNext) { const pager = el('div', {class: 'dt-pager'}); wrap.append(pager); renderPager(pager, {show: true, status: rows.length ? `Showing ${offset + 1}–${offset + rows.length}` : 'No calls', hasPrevious: offset > 0, hasNext, prevLabel: 'Previous calls', nextLabel: 'Next calls', onPrevious: () => { offset = Math.max(0, offset - 50); cursor = ''; void load(); }, onNext: () => { offset += rows.length || 50; cursor = next || ''; void load(); }}); }
    body.replaceChildren(wrap);
  };
  void load();
  return panel;
}

export async function developerConsolePage(target: HTMLElement, zone = 'UTC'): Promise<void> {
  const docs = el('section', {class: 'panel developer-docs'}, sectionHead('Developer resources', 'Build against the versioned public API and OAuth2 endpoints.'),
    el('div', {class: 'actions'}, el('a', {class: 'button secondary', href: '/api/v1/openapi.json', target: '_blank', rel: 'noreferrer'}, 'OpenAPI'), el('a', {class: 'button secondary', href: '/docs', target: '_blank', rel: 'noreferrer'}, 'API docs')));
  target.replaceChildren(docs, credentialSection(zone), oauthSection(), webhookSection(zone), deliverySection(zone), explorerSection(zone));
}
