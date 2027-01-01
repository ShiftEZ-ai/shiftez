/** Read-only Recent agent calls panel, split from agent_access.ts so System › Operations and Configuration do not load
 *  the OAuth consent and grant management pages on cold mount. */
import {alive,badge,dateUnits,el,emptyLine,formatDate,formatTime,iconButton,notify,sectionHead,table,unavailableNote,type Tone} from './dom.js';
import {get,onSessionReset,readOutcome,sessionChanged,sessionKey} from './api.js';
import {noteAdminAgentGrants} from './agent_link.js';
import {skeleton} from './loading.js';
import {renderPager} from './table_view.js';
import type {AgentCallList,AgentCallRow,AgentGrantList} from './generated.js';

onSessionReset(() => {
  noteAdminAgentGrants(null);
  document.querySelectorAll('.agent-calls-section').forEach(section => section.remove());
});

/** Probe `/api/agent-grants` once to decide Configuration nav visibility when agent access is off. */
export async function probeAdminAgentGrants(): Promise<number | null> {
  const outcome = await readOutcome(() => get<AgentGrantList>('/api/agent-grants'), r => r.grants.length === 0);
  if (outcome.status === 'unavailable') return null;
  noteAdminAgentGrants(outcome.data.grants.length);
  return outcome.data.grants.length;
}

const AGENT_CALLS_PAGE_SIZE = 25;

function formatStamp(iso: string, zone: string): HTMLElement {
  return el('span', {}, dateUnits([formatDate(iso, zone)]), el('small', {class: 'muted'}, ' ' + formatTime(iso, zone)));
}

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

function agentCallOutcomeCell(row: AgentCallRow): HTMLElement {
  // The transport can return 200 even when the downstream tool refused the call.
  const outcome = badge(row.outcome, agentCallOutcomeTone(row.outcome));
  const facts: HTMLElement[] = [];
  if (row.transport_status != null) facts.push(el('div', {}, `Transport HTTP ${row.transport_status}`));
  if (row.downstream_status != null) facts.push(el('div', {}, `Downstream HTTP ${row.downstream_status}`));
  if (row.elapsed_ms != null) facts.push(el('div', {}, `Elapsed ${row.elapsed_ms} ms`));
  if (row.error_code && row.error_code !== row.outcome) {
    facts.push(el('div', {}, 'Error code ', el('code', {}, row.error_code)));
  }
  if (!facts.length) return outcome;
  return el('div', {}, outcome, el('details', {},
    el('summary', {'aria-label': `Call details for ${row.tool}`}, 'Call details'), ...facts));
}

function agentCallReferenceCell(row: AgentCallRow): HTMLElement | null {
  if (!row.correlation_id?.trim()) return null;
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

export type ReadAgentCalls = (cursor: string | undefined, limit: number) => Promise<AgentCallList>;

/** Read-only Recent agent calls panel (permitted admins, auditors and operators). */
export function recentAgentCallsSection(opts: {
  zone: string;
  read?: ReadAgentCalls;
}): HTMLElement {
  const readFn: ReadAgentCalls = opts.read ?? ((cursor, limit) => {
    const query = new URLSearchParams({limit: String(limit)});
    if (cursor) query.set('cursor', cursor);
    return get<AgentCallList>(`/api/agent-calls?${query}`);
  });
  const section = el('section', {class: 'panel agent-calls-section'});
  const body = el('div');
  const pager = el('div', {class: 'dt-pager'});
  section.append(sectionHead('Recent agent calls', ''), body);
  const session = sessionKey();
  const cursors: string[] = [];
  let firstTotal = 0;

  const load = async (): Promise<void> => {
    if (session !== sessionKey()) return;
    body.replaceChildren(skeleton('table', 'Loading recent agent calls…'));
    pager.replaceChildren();
    pager.remove();
    const cursor = cursors.at(-1);
    const outcome = await readOutcome(() => readFn(cursor, AGENT_CALLS_PAGE_SIZE), r => r.calls.length === 0)
      .catch(error => { if (!sessionChanged(error)) throw error; });
    if (!outcome || session !== sessionKey() || !alive(section)) return;
    if (outcome.status === 'unavailable') {
      body.replaceChildren(unavailableNote('recent agent calls', outcome.error, {
        retry: () => void load(),
        what: 'recent agent calls',
      }));
      return;
    }
    const data = outcome.data;
    // Counts refer to this walk through the log. Newer calls only appear on a fresh first page.
    if (!cursor) firstTotal = data.total;
    body.replaceChildren(!data.calls.length ? emptyLine('No agent calls recorded.') : table(
      ['Time', 'Account', 'Agent', 'Tool', 'Outcome', 'Reference'],
      data.calls.map(call => [
        formatStamp(call.created_at, opts.zone),
        call.identity_display_name || 'Account not available',
        agentCallClientCell(call),
        el('span', {class: 'mono'}, call.tool),
        agentCallOutcomeCell(call),
        agentCallReferenceCell(call),
      ]),
    ));
    const offset = cursors.length * AGENT_CALLS_PAGE_SIZE;
    const next = data.next_cursor;
    if (cursor || next) {
      section.append(pager);
      renderPager(pager, {
        show: true,
        status: data.calls.length ? `${offset + 1}–${offset + data.calls.length} of ${firstTotal}` : '',
        hasPrevious: !!cursor,
        hasNext: !!next,
        prevLabel: 'Previous agent calls',
        nextLabel: 'Next agent calls',
        onPrevious: () => {
          cursors.pop();
          void load();
        },
        onNext: () => {
          if (!next) return;
          cursors.push(next);
          void load();
        },
      });
    }
  };
  void load();
  return section;
}
