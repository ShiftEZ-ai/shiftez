/** Single-shift optimistic grid updates with honest saving state and exact per-operation rollback (Refs #1227).
 *  Cleanly composable with grid patchers (planner_week.ts / schedule_grid.ts): a grid registers its own single-shift
 *  cell renderer via `registerOptimisticRenderer`, so visible text, team-box grouping, and accessible `aria-label`
 *  always come from the grid's one renderer and never drift apart. Each in-flight save gets its own `opId`, so a
 *  refused save rolls back ONLY that exact operation and never clobbers another shift in the cell or a later save. */
import {onSessionReset} from './api.js';
import {savingMark} from './loading.js';
import type {Row} from './types.js';

export interface OptimisticShiftRenderer {
  /** Applies unconfirmed edit `opId` for `shiftId` in place with honest saving state. Returns false when this grid
   *  does not currently contain `shiftId`. */
  beginOp: (shiftId: string, opId: number, nextShift: Row) => boolean;
  /** Reconciles `opId` for `shiftId` with server-confirmed `confirmedShift`, clearing saving marks when no newer op
   *  for `shiftId` remains pending. */
  confirmOp: (shiftId: string, opId: number, confirmedShift: Row) => void;
  /** Rolls back ONLY `opId` for `shiftId`, preserving all other shifts in the cell and any later pending/confirmed
   *  edits on `shiftId`. */
  rollbackOp: (shiftId: string, opId: number) => void;
}

export interface OptimisticShiftHandle {
  /** Reconciles this optimistic operation with the server-confirmed shift row, clearing its saving markers. */
  confirm: (confirmedShift?: Row) => void;
  /** Rolls back ONLY this optimistic operation without clobbering later pending or confirmed edits. */
  rollback: () => void;
}

const renderers = new WeakMap<HTMLElement, OptimisticShiftRenderer>();
let opSequence = 0;
const activeOps = new Map<number, {shiftId: string; rollback: () => void}>();

/** Registers a grid's single-shift optimistic renderer (called by Week/Month/Schedule grid renderers). */
export function registerOptimisticRenderer(host: HTMLElement, renderer: OptimisticShiftRenderer): void {
  renderers.set(host, renderer);
}

/** Whether any unconfirmed optimistic grid edit is currently in flight. */
export function hasPendingOptimisticShifts(): boolean {
  return activeOps.size > 0;
}

/** Count of unconfirmed optimistic grid edits currently in flight. */
export function pendingOptimisticCount(): number {
  return activeOps.size;
}

/** Looks up the active optimistic renderer for `host` (or its `.wk-grid` / `.sg-grid` child). */
function findRenderer(host: HTMLElement | null): OptimisticShiftRenderer | null {
  if (!host) return null;
  const direct = renderers.get(host);
  if (direct) return direct;
  const nested = host.querySelector<HTMLElement>('.wk-grid, .sg-grid');
  return nested ? (renderers.get(nested) ?? null) : null;
}

const dispatchOptimistic = (name: string, detail: Record<string, unknown>): void => {
  if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
    window.dispatchEvent(new CustomEvent(name, {detail}));
  }
};

/** Stamps honest visible + accessible saving state on every rendered chip (and team box) for `shiftId` inside `root`
 *  using shared CSS classes and `loading.ts` `savingMark` (zero inline styles). */
export function markShiftSaving(root: ParentNode, shiftId: string): void {
  const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(shiftId) : shiftId;
  const chips = [...root.querySelectorAll<HTMLElement>(`.pchip[data-shift="${escaped}"]`)].filter(c => c.dataset.shift === shiftId);
  const touchedBoxes = new Set<HTMLElement>();
  for (const chip of chips) {
    chip.classList.add('is-saving');
    chip.setAttribute('data-saving', 'true');
    chip.setAttribute('aria-busy', 'true');
    const label = chip.getAttribute('aria-label');
    if (label && !label.endsWith(', saving')) chip.setAttribute('aria-label', `${label}, saving`);
    if (!chip.querySelector('[data-optimistic-saving]')) {
      const mark = savingMark('Saving…');
      mark.setAttribute('data-optimistic-saving', '');
      mark.setAttribute('aria-hidden', 'true');
      chip.append(mark);
    }
    const box = typeof chip.closest === 'function' ? chip.closest<HTMLElement>('.team-box') : null;
    if (box) touchedBoxes.add(box);
  }
  for (const box of touchedBoxes) {
    box.setAttribute('data-saving', 'true');
    const label = box.getAttribute('aria-label');
    if (label && !label.endsWith(', saving')) box.setAttribute('aria-label', `${label}, saving`);
  }
  if (!chips.length && root instanceof HTMLElement && !root.querySelector('[data-optimistic-saving]')) {
    const mark = savingMark('Saving…');
    mark.setAttribute('data-optimistic-saving', '');
    root.append(mark);
  }
}

const defaultScheduleHost = (): HTMLElement | null => {
  if (typeof document === 'undefined') return null;
  if (typeof document.getElementById === 'function') return document.getElementById('schedule-view');
  return typeof document.querySelector === 'function' ? document.querySelector<HTMLElement>('#schedule-view') : null;
};

/** Applies an unconfirmed shift edit immediately to the visible grid with honest saving indicators, returning a handle
 *  to confirm (on 200 OK) or roll back ONLY this edit (on refusal, 503, or network error). Returns null when no grid
 *  renders this shift (e.g., off-screen period or non-schedule view). */
export function beginOptimisticShift(
  shiftId: string,
  proposedShift: Row,
  host?: HTMLElement | null,
): OptimisticShiftHandle | null {
  if (typeof document === 'undefined') return null;
  const root = host ?? defaultScheduleHost();
  const renderer = findRenderer(root);
  if (!renderer) return null;
  const opId = ++opSequence;
  if (!renderer.beginOp(shiftId, opId, proposedShift)) return null;
  let settled = false;
  const finish = (outcome: 'confirmed' | 'rolled-back', run: () => void) => {
    if (settled) return;
    settled = true;
    activeOps.delete(opId);
    run();
    if (activeOps.size === 0) dispatchOptimistic('rota-optimistic-settled', {shiftId, opId, outcome});
  };
  const handle: OptimisticShiftHandle = {
    confirm(confirmedShift?: Row) {
      finish('confirmed', () => {
        const current = findRenderer(host ?? defaultScheduleHost());
        if (current === renderer) current.confirmOp(shiftId, opId, confirmedShift ?? proposedShift);
      });
    },
    rollback() {
      finish('rolled-back', () => {
        const current = findRenderer(host ?? defaultScheduleHost());
        if (current === renderer) current.rollbackOp(shiftId, opId);
      });
    },
  };
  activeOps.set(opId, {shiftId, rollback: handle.rollback});
  dispatchOptimistic('rota-optimistic-started', {shiftId, opId});
  return handle;
}

/** Rolls back and forgets every pending optimistic grid edit (called on session reset / sign-out / leaving). */
export function rollbackAllOptimisticShifts(): void {
  for (const op of [...activeOps.values()]) op.rollback();
}

onSessionReset(rollbackAllOptimisticShifts);
