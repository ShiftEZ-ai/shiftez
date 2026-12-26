/** The address side of agent access: an OAuth request that waits for the sign-in, the consent page's address, and how
 *  many agents an administrator is known to have. The pages themselves are agent_access.ts. */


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
export const knownAdminAgentGrants = (): number | null => adminGrantsCount;
export const noteAdminAgentGrants = (count: number | null): void => {
  adminGrantsCount = count;
};
