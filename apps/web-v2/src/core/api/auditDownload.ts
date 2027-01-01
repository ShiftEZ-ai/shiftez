import { getLatestSessionId, getSessionGeneration } from './client';

const mediaTypes = { csv: 'text/csv', jsonl: 'application/x-ndjson' };
export type AuditFormat = keyof typeof mediaTypes;

export function auditSession() {
  const id = getLatestSessionId();
  const generation = getSessionGeneration();
  return {
    id, generation,
    current: () => !!id && getSessionGeneration() === generation && getLatestSessionId() === id,
  };
}

// The JSON client would parse a one-record JSONL file and discard export headers.
export async function downloadAudit(
  session: ReturnType<typeof auditSession>,
  format: AuditFormat,
  filters: URLSearchParams,
  signal: AbortSignal,
) {
  if (!session.id || !session.current()) throw new Error('Session changed');
  const mime = mediaTypes[format];
  const response = await fetch(`/api/audit.${format}?${filters}`, {
    headers: { Accept: mime, 'X-Session-Id': session.id, 'X-Rota-Client': 'web-v2' },
    credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
  });
  const returned = response.headers.get('X-Session-Id');
  if (response.status !== 200 || (returned && returned !== session.id) ||
      response.headers.get('Content-Type')?.split(';')[0] !== mime) {
    throw new Error('Audit export refused');
  }
  const blob = await response.blob();
  signal.throwIfAborted();
  if (!session.current()) throw new Error('Session changed');
  const link = document.createElement('a');
  link.download = `audit.${format}`;
  const url = URL.createObjectURL(blob);
  try {
    link.href = url;
    link.click();
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  return response.headers.has('X-Export-Truncated');
}
