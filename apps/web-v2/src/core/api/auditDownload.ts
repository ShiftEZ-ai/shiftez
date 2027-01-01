import type { bindSessionRead } from './client';

const mediaTypes = { csv: 'text/csv', jsonl: 'application/x-ndjson' };
export type AuditFormat = keyof typeof mediaTypes;

// The JSON client would parse a one-record JSONL file and discard export headers.
export async function downloadAudit(
  session: ReturnType<typeof bindSessionRead>,
  format: AuditFormat,
  filters: URLSearchParams,
  signal: AbortSignal,
) {
  const response = await session.get(`/api/audit.${format}?${filters}`, mediaTypes[format], signal);
  session.check(signal);
  const blob = await response.blob();
  session.check(signal);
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
