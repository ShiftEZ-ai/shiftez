/** Read-only Recent agent calls panel, split from agent_access.ts so System › Operations and Configuration do not load
 *  the OAuth consent and grant management pages on cold mount. */
import {alive,badge,dateUnits,el,emptyLine,formatDate,formatTime,iconButton,notify,sectionHead,table,unavailableNote,type Tone} from './dom.js';
import {get,onSessionReset,readOutcome} from './api.js';
import {noteAdminAgentGrants} from './agent_link.js';
import {skeleton} from './loading.js';
import {renderPager} from './table_view.js';
import type {AgentCallList,AgentCallRow,AgentGrantList} from './generated.js';

onSessionReset(() => {
  noteAdminAgentGrants(null);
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
