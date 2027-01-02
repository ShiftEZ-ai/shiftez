import {cataloguePath, SESSION_HEADER} from './boot_reads.js';
import {loadingClock} from './loading_clock.js';

// The words and the line of the start-up screen wait 300 ms (loading.ts SHOW_AFTER), so a quick start never flashes them;
// the logo does not wait (below). This script runs before the page's body and before the styles, which it would
// otherwise wait for: without it nothing is marked and the screen shows at once.
document.documentElement.classList.add('starting');
setTimeout(() => document.documentElement.classList.remove('starting'), 300);

// What the app always asks first, asked while its code is still loading: the account and the live baseline, or signed out
// the account and the ways to sign in. The app takes each answer over once (api.ts earlyReply), only while the browser
// still holds the cookies it was asked with. A link that opens its own page (app.ts accountLink) asks for neither. The
// notice header is the contract's (api.ts clientHeaders), pinned by tests/test_web_loading.py.
if (!/^\/(?:invite|reset)\//.test(location.pathname)) {
  type Early = {reply: Promise<Response>, at: number, answered: number, stop: AbortController};
  const cookies = document.cookie, signedIn = /(?:^|[ -])rota_csrf=/.test(cookies);
  const client = /\/assets\/([^/]+)\/[^/]*$/.exec((document.currentScript as HTMLScriptElement | null)?.src ?? '')?.[1] ?? '';
  const early = {cookies, taken: false, replies: new Map<string, Early>()};
  const ask = (path: string, session?: string) => {
    const stop = new AbortController(), reply = fetch(path, {credentials: 'same-origin', cache: 'no-store', signal: stop.signal,
      headers: {Accept: 'application/json', 'X-Rota-Client': client, 'X-Rota-Notice-Kinds': 'duty_reminder',
        ...session ? {[SESSION_HEADER]: session} : {}}});
    const asked: Early = {reply, at: Date.now(), answered: 0, stop};
    const answered = () => { asked.answered = Date.now(); };
    reply.then(answered, answered);
    early.replies.set(path, asked);
    return reply;
  };
  (globalThis as {rotaEarly?: unknown}).rotaEarly = early;
  // Signed in, the app's files (scripts/preload_web.py names them) are asked for beside the page's own script, which
  // would ask only once it runs, then the Schedule's where the address opens it on a wide screen: a phone draws less of
  // it. Signed out, the sign-in form comes without them.
  const base = (document.currentScript as HTMLScriptElement | null)?.src;
  const files = (name: string) => document.querySelector<HTMLMetaElement>(`meta[name=${name}]`)?.content.split(' ') ?? [];
  const schedule = /^#schedule\b/.test(location.hash) && !matchMedia('(max-width: 720px)').matches;
  if (signedIn && base) for (const name of [...files('rota-app'), ...schedule ? files('rota-schedule') : []])
    document.head.append(Object.assign(document.createElement('link'), {rel: 'modulepreload', fetchPriority: 'low', href: new URL(name, base).href}));
  const current = ask('/api/me');
  const account = current.then(r => r.ok ? r.clone().json() : null).catch(() => null);
  // A successful start records the account and its first reads here.  A browser that already knows this is a
  // billing-only account has no live baseline to read.  A new browser still asks both endpoints together.  The
  // pulse is deliberately left independent of /api/me so its refusal cannot add a round trip to startup.
  const home = () => location.href === location.origin + '/#home';
  let knownBillingOnly = false, freshHome = false;
  if (signedIn) {
    try {
      const stored = localStorage.getItem('rota.first-reads');
      freshHome = stored === null && home();
      const known = JSON.parse(stored || 'null');
      const accountTuple = typeof known?.account === 'string' ? JSON.parse(known.account) : known?.account;
      knownBillingOnly = Array.isArray(accountTuple?.[2]) && accountTuple[2].length === 1 && accountTuple[2][0] === 'billing';
    } catch { /* storage is optional */ }
  }
  const baseline = signedIn ? knownBillingOnly ? Promise.resolve(null) : ask('/api/pulse') : ask('/auth/config');
  // Then what this address asked for before its first page the last time this account opened it here (api.ts
  // endFirstReads), unless the app is here and asks itself. After the baseline, which must be older than what is shown.
  if (signedIn) void Promise.all([account, baseline, current]).then(async ([me, pulse, response]) => {
    if (early.taken || !me) return;
    const stored = localStorage.getItem('rota.first-reads');
    // A first Home visit has no saved paths. Only ask for the lean department lists when the account
    // grants both permissions checked by /api/catalogues and the live baseline still agrees with it.
    if (freshHome && stored === null && pulse?.ok && me.identity_id && me.department?.id && me.support === null
      && Array.isArray(me.permissions) && me.permissions.includes('catalogue.read') && me.permissions.includes('membership.create')) {
      const session = response.headers.get(SESSION_HEADER);
      const live = await pulse.clone().json();
      if (session && live.department_id === me.department.id && Array.isArray(me.roles) && me.roles.length
        && JSON.stringify(live.roles) === JSON.stringify(me.roles) && !early.taken && cookies === document.cookie
        && home() && localStorage.getItem('rota.first-reads') === null) {
        void ask(cataloguePath(undefined, true, true), session).catch(() => {});
      }
      return;
    }
    const known = JSON.parse(stored || 'null');
    if (known?.account !== JSON.stringify([me.identity_id, me.department.id, me.roles])) return;
    // The days of another day's visit are asked for only where the address itself names its day.
    const sameDays = known.day === new Date().toDateString() || /\d{4}-\d\d-\d\d/.test(location.hash);
    for (const path of known.reads[location.hash] ?? []) if (sameDays || !/=\d{4}-\d\d-\d\d/.test(path)) void ask(path).catch(() => {});
  }).catch(() => { /* the app asks */ });
}

// The page's recovery when the app cannot start. index.html requests this script before the app module and its
// preloads (issue 3273): fetched after them, a burst of failed requests took this script down with the bundle and left
// the start-up screen with no app, no error and no Retry. So it runs before the module script exists, and hears that
// script's failure (an error event at the element, not bubbling) in the capture phase. The build versions the bundle's
// path (/assets/<version>/app.js, packages/web_assets.py), so the page's one module script is known by its type.
const moduleFailed = (event: Event) => {
  const script = event.target;
  if (!(script instanceof HTMLScriptElement) || script.type !== 'module') return;
  document.removeEventListener('error', moduleFailed, true);
  const boot = document.querySelector('#main.boot');
  if (!boot) return;
  // The same words as the app's own start-up failure (app.ts bootFailure, N-12).
  const heading = boot.querySelector('h1');
  boot.classList.add('boot-failed');
  heading?.removeAttribute('data-brand-name');  // from here on it says what failed, not the app's name
  heading?.replaceChildren('The rota can’t be reached');
  // The bundle failed, not necessarily the server: the deployment's own short name goes in once
  // the public branding answers (the same field brand.ts paints into [data-brand-short]).
  void brandingRead.then(b => {
    const short = typeof b?.short_name === 'string' ? b.short_name.trim() : '';
    if (short && short.length <= 40 && heading?.isConnected) heading.textContent = `${short} can’t be reached`;
  });
  const message = document.createElement('p');
  message.setAttribute('role', 'alert');
  message.textContent = 'This is not an empty rota. No schedule could be retrieved. Use the approved departmental fallback and contact support.';
  const reload = document.createElement('button');
  reload.type = 'button';
  reload.className = 'button primary';
  reload.textContent = 'Reload';
  reload.addEventListener('click', () => location.reload());
  boot.querySelector('p, .loading')?.replaceWith(message);
  boot.append(reload);
  reload.focus();
};
document.addEventListener('error', moduleFailed, true);

// A module that never answers (a server restarting, F-L1) fires no error: the static start-up wait follows the same
// timing and words as every skeleton (loading.ts RETRY_AFTER, READ_TIMEOUT, WAIT_WORDS; kept equal by
// tests/test_web_loading.py; the build inlines the shared clock): the moving line alone, then after 15 s one quiet line
// under it, "Still loading · 0:15", ticking; past READ_TIMEOUT "Didn’t load in 1:00." with Retry (a reload). Once the app
// runs it puts its own wait in place and this stops.
const RETRY_AFTER = 15000, READ_TIMEOUT = 60_000;
const SLOW_WORDS = 'Still loading', TIMED_OUT_WORDS = 'Didn’t load in';
const startupWait = () => document.querySelector('#main.boot > .sk-boot:not([data-born])');
setTimeout(() => {
  const wait = startupWait();
  if (!wait) return;
  const line = document.createElement('p'), time = document.createElement('span');
  line.className = 'sk-slow';
  time.className = 'elapsed-time';
  time.setAttribute('aria-hidden', 'true');
  line.append(`${SLOW_WORDS} · `, time);
  wait.append(line);
  const live = document.createElement('p');
  live.className = 'sr-only';
  live.setAttribute('role', 'status');
  wait.append(live);
  live.textContent = SLOW_WORDS;  // said once; the clock is not re-announced
  const tick = () => {
    if (!wait.isConnected) { clearInterval(timer); return; }
    const ms = performance.now();
    if (ms < READ_TIMEOUT) { time.textContent = loadingClock(ms); return; }
    clearInterval(timer);
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.className = 'link-button';
    retry.textContent = 'Retry';
    retry.addEventListener('click', () => location.reload());
    line.replaceChildren(`${TIMED_OUT_WORDS} ${loadingClock(READ_TIMEOUT)}. `, retry);
    live.textContent = line.textContent || '';
    wait.removeAttribute('aria-busy');
  };
  const timer = setInterval(tick, 1000);
  tick();
}, RETRY_AFTER);

// The organisation's logo and name, asked for before the styles and the app's own code, so that they are there from the
// first picture; index.html preloads the same request. The app takes this answer over (app.ts readBranding) and draws the
// same logo in the same place on its signed-out screens (brand.ts paintLogo): the wordmark when there is one, else the
// emblem. Nothing is drawn until the answer is here; the bundled emblem, which would flash before the organisation's own,
// stands in only when the read or both logos fail, or when no logo is here after LOGO_WAIT.
type Branding = Partial<Record<'app_name' | 'short_name' | 'emblem_url' | 'emblem_alt' | 'wordmark_url' | 'wordmark_alt', unknown>>;
const LOGO_WAIT = 3000;
const bundledLogo = document.querySelector<HTMLLinkElement>('link[rel=icon]')?.href;
const brandingRead: Promise<Branding | null> = fetch('/api/branding').then(r => r.ok ? r.json() : null).catch(() => null);
(globalThis as {rotaBranding?: Promise<unknown>}).rotaBranding = brandingRead;
// The preloaded answer can be here before the page's body is.
const parsed = new Promise<unknown>(done => {
  if (document.readyState === 'loading') document.addEventListener('readystatechange', done, {once: true}); else done(null);
});
const drawLogo = (url: string | undefined, alt: unknown, wordmark: boolean) => {
  const logo = document.querySelector<HTMLImageElement>('#main.boot > .brand-logo');
  if (!logo || !url) return;
  logo.src = url;
  logo.alt = typeof alt === 'string' ? alt : '';
  logo.classList.toggle('brand-wordmark', wordmark);
  logo.classList.toggle('brand-supplied', !bundledLogo?.endsWith(url));  // as supplied, not the bundled one's circle
};
const logoWait = setTimeout(() => drawLogo(bundledLogo, '', false), LOGO_WAIT);
void brandingRead.then(async b => {
  const logos = (['wordmark', 'emblem'] as const).flatMap(kind => {
    const url = b?.[`${kind}_url`];
    // This site's own paths only, as in brand.ts.
    return typeof url === 'string' && /^\/(?!\/)/.test(url) ? [{kind, url, image: Object.assign(new Image(), {fetchPriority: 'high'})}] : [];
  });
  if (logos[0]) logos[0].image.src = logos[0].url;  // on its way before the page's body is read
  await parsed;
  const name = document.querySelector('#main.boot > [data-brand-name]');
  if (name && typeof b?.app_name === 'string' && b.app_name.trim()) name.textContent = b.app_name;
  for (const {kind, url, image} of logos) {
    image.src = url;
    try { await image.decode(); } catch { continue; }
    clearTimeout(logoWait);
    drawLogo(url, b?.[`${kind}_alt`], kind === 'wordmark');
    return;
  }
  clearTimeout(logoWait);
  drawLogo(bundledLogo, '', false);
});

// The stored theme applies before the first paint (LIVE-15): this classic script runs as <head> is parsed. It reads the
// same key and values as theme.ts (rota.prefs), which applies it again once the app loads; anything unreadable leaves the
// CSS system theme.
try {
  const stored = JSON.parse(localStorage.getItem('rota.prefs') || '{}').theme;
  if (stored === 'light' || stored === 'dark') document.documentElement.setAttribute('data-theme', stored);
} catch { /* nothing stored, or storage blocked: system theme */ }
