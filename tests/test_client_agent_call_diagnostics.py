"""The shared call log renders only observed diagnostics and server references."""
import json

from .test_client_agent_access import AGENT_DOM, _run_node


def test_recent_agent_calls_keep_the_outcome_and_omit_unobserved_details(client_modules):
    module = json.dumps((client_modules / "agent_calls.js").as_uri())
    result = _run_node(AGENT_DOM + f"""
globalThis.CSS = {{escape: String}};
globalThis.matchMedia = () => ({{matches: false, addEventListener() {{}}, removeEventListener() {{}}}});
const {{recentAgentCallsSection}} = await import({module});
""" + """
const row = {id: 'internal-id', created_at: '2026-10-12T11:00:00Z', client_name: 'Helper',
             tool: 'find_colleague', outcome: 'OK', correlation_id: 'server-ref'};
const calls = [
  row,
  {...row, correlation_id: undefined, transport_status: null, downstream_status: null, elapsed_ms: null,
    error_code: null},
  {...row, correlation_id: '', outcome: 'DATABASE_READ_TIMEOUT', transport_status: 200,
    downstream_status: 503, elapsed_ms: 0, error_code: 'DATABASE_READ_TIMEOUT'},
  {...row, correlation_id: ' ', outcome: 'TOOL_ERROR', error_code: 'FORBIDDEN'},
  {...row, correlation_id: null, outcome: 'INVALID_PARAMS', error_code: 'INVALID_PARAMS'},
  {...row, correlation_id: '', outcome: 'INTERNAL_ERROR', transport_status: null,
    downstream_status: 502, elapsed_ms: 12},
];
const host = recentAgentCallsSection({zone: 'UTC', read: async () => ({calls, total: calls.length})});
document.body.append(host);
await until('calls missing', () => host.querySelector('th'));
console.log(JSON.stringify({
  outcomes: host.querySelectorAll('.badge').map(b => b.textContent),
  details: host.querySelectorAll('details').map(d => d.querySelectorAll('div').map(line => line.textContent)),
  copies: host.querySelectorAll('button').map(b => b.getAttribute('aria-label')).filter(s => s?.startsWith('Copy')),
  internalId: host.textContent.includes('internal-id'),
}));
process.exit(0);
""")
    assert result["outcomes"] == ["OK", "OK", "DATABASE READ TIMEOUT", "TOOL ERROR", "INVALID PARAMS", "INTERNAL ERROR"]
    assert result["details"] == [
        ["Transport HTTP 200", "Downstream HTTP 503", "Elapsed 0 ms"],
        ["Error code FORBIDDEN"],
        ["Downstream HTTP 502", "Elapsed 12 ms"],
    ]
    assert result["copies"] == ["Copy reference server-ref"]
    assert not result["internalId"]
