export interface FreshnessState {
  findingsNow: number | null;
  coverageNow: number | null;
  outOfDate: boolean;
  waitMark: boolean;
}

export const fresh = (
  findingsNow: number | null = null,
  coverageNow: number | null = null,
): FreshnessState => ({
  findingsNow,
  coverageNow,
  outOfDate: false,
  waitMark: false,
});
export function beginRecheck(state: FreshnessState): FreshnessState {
  return { ...state, outOfDate: true, waitMark: true };
}
export function completeRecheck(
  state: FreshnessState,
  findingsNow: number,
  coverageNow: number,
): FreshnessState {
  return { findingsNow, coverageNow, outOfDate: false, waitMark: false };
}
export function failRecheck(state: FreshnessState): FreshnessState {
  return { ...state, outOfDate: true, waitMark: false };
}
export function freshnessLabel(
  state: FreshnessState,
): "checking" | "out-of-date" | "checked" | "not-checked" {
  if (state.waitMark) return "checking";
  if (state.outOfDate) return "out-of-date";
  if (state.findingsNow === null || state.coverageNow === null)
    return "not-checked";
  return "checked";
}
export function canShowGreenBadge(state: FreshnessState): boolean {
  return freshnessLabel(state) === "checked";
}
