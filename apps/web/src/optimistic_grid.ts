/** Single-shift optimistic grid updates with honest saving state and exact rollback (Refs #1227).
 *  Cleanly composable with grid patchers (planner_week.ts / schedule_grid.ts): a grid registers its own single-shift
 *  cell renderer via `registerOptimisticRenderer`, so visible text, team-box grouping, and accessible `aria-label`
 *  always come from the grid's one renderer and never drift apart. */
import {onSessionReset} from './api.js';
import {savingMark} from './loading.js';
import type {Row} from './types.js';

export interface OptimisticShiftSnapshot {
  restore: () => void;
}

export interface OptimisticShiftRenderer {
  /** Re-renders `shiftId` in place with `nextShift` (marking honest saving state when `saving` is true), returning an
   *  exact rollback snapshot, or null when this grid does not currently contain `shiftId`. */
  renderShift: (shiftId: string, nextShift: Row, saving: boolean) => OptimisticShiftSnapshot | null;
}

export interface OptimisticShiftHandle {
  /** Reconciles the optimistic cell with the server-confirmed shift row, clearing all saving markers. */
  confirm: (confirmedShift?: Row) => void;
  /** Restores the exact pre-click DOM snapshot (visible text, grouping, aria-label, classes, and state). */
  rollback: () => void;
}

const renderers = new WeakMap<HTMLElement, OptimisticShiftRenderer>();
const pendingSnapshots = new Map<string, OptimisticShiftSnapshot>();

/** Registers a grid's single-shift optimistic renderer (called by Week/Month/Schedule grid renderers). */
export function registerOptimisticRenderer(host: HTMLElement, renderer: OptimisticShiftRenderer): void {
  renderers.set(host, renderer);
}

/** Looks up the active optimistic renderer for `host` (or its `.wk-grid` / `.sg-grid` child). */
function findRenderer(host: HTMLElement | null): OptimisticShiftRenderer | null {
  if (!host) return null;
  const direct = renderers.get(host);
  if (direct) return direct;
  const nested = host.querySelector<HTMLElement>('.wk-grid, .sg-grid');
  return nested ? (renderers.get(nested) ?? null) : null;
}

/** Stamps honest visible + accessible saving state on every rendered chip (and team box) for `shiftId` inside `root`
 *  using shared CSS classes and `loading.ts` `savingMark` (zero inline styles). */
export function markShiftSaving(root: ParentNode, shiftId: string): void {
  const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(shiftId) : shiftId;
  const chips = [...root.querySelectorAll<HTMLElement>(`.pchip[data-shift="${escaped}"]`)];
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
 *  to confirm (on 200 OK) or roll back cleanly (on refusal, 503, or network error). Returns null when no grid renders
 *  this shift (e.g., off-screen period or non-schedule view). */
export function beginOptimisticShift(
  shiftId: string,
  proposedShift: Row,
  host?: HTMLElement | null,
): OptimisticShiftHandle | null {
  if (typeof document === 'undefined') return null;
  const root = host ?? defaultScheduleHost();
  const renderer = findRenderer(root);
  if (!renderer) return null;
  const existing = pendingSnapshots.get(shiftId);
  const snap = renderer.renderShift(shiftId, proposedShift, true);
  if (!snap) return null;
  const rollbackTarget = existing ?? snap;
  pendingSnapshots.set(shiftId, rollbackTarget);
  let settled = false;
  return {
    confirm(confirmedShift?: Row) {
      if (settled) return;
      settled = true;
      if (pendingSnapshots.get(shiftId) === rollbackTarget) pendingSnapshots.delete(shiftId);
      const currentRenderer = findRenderer(host ?? defaultScheduleHost());
      currentRenderer?.renderShift(shiftId, confirmedShift ?? proposedShift, false);
    },
    rollback() {
      if (settled) return;
      settled = true;
      if (pendingSnapshots.get(shiftId) === rollbackTarget) pendingSnapshots.delete(shiftId);
      rollbackTarget.restore();
    },
  };
}

/** Rolls back and forgets every pending optimistic grid edit (called on session reset / sign-out). */
export function rollbackAllOptimisticShifts(): void {
  for (const [id, snap] of [...pendingSnapshots]) {
    pendingSnapshots.delete(id);
    snap.restore();
  }
}

onSessionReset(rollbackAllOptimisticShifts);
