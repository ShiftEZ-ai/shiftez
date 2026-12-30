import type { ScheduleViewId } from "./types";

export interface SavedScheduleView {
  id: string;
  name: string;
  view: ScheduleViewId;
  filters: Record<string, string>;
  locked?: boolean;
}

export interface ViewStoreState {
  active: ScheduleViewId;
  saved: SavedScheduleView[];
  locked: boolean;
  dirty: boolean;
  undoDepth: number;
}

const views: ScheduleViewId[] = [
  "week",
  "day",
  "month",
  "year",
  "people",
  "coverage",
  "list",
];
const isView = (value: string | null | undefined): value is ScheduleViewId =>
  Boolean(value && views.includes(value as ScheduleViewId));

export function viewFromUrl(search: string): ScheduleViewId | undefined {
  return isView(new URLSearchParams(search).get("look"))
    ? (new URLSearchParams(search).get("look") as ScheduleViewId)
    : undefined;
}

export function viewUrl(search: string, view: ScheduleViewId): string {
  const params = new URLSearchParams(search);
  params.set("look", view);
  return `?${params.toString()}`;
}

export function createViewStore(
  initial: Partial<ViewStoreState> = {},
): ViewStoreState {
  return {
    active: initial.active ?? "week",
    saved: [...(initial.saved ?? [])],
    locked: initial.locked ?? false,
    dirty: initial.dirty ?? false,
    undoDepth: initial.undoDepth ?? 0,
  };
}

export function selectView(
  state: ViewStoreState,
  active: ScheduleViewId,
): ViewStoreState {
  return { ...state, active };
}
export function markDirty(state: ViewStoreState, dirty = true): ViewStoreState {
  return { ...state, dirty };
}
export function pushUndo(state: ViewStoreState): ViewStoreState {
  return { ...state, dirty: true, undoDepth: state.undoDepth + 1 };
}
export function undoView(state: ViewStoreState): ViewStoreState {
  return state.undoDepth
    ? { ...state, undoDepth: state.undoDepth - 1, dirty: state.undoDepth > 1 }
    : state;
}
export function lockView(state: ViewStoreState, locked = true): ViewStoreState {
  return { ...state, locked };
}
export function saveView(
  state: ViewStoreState,
  view: SavedScheduleView,
): ViewStoreState {
  return {
    ...state,
    saved: [...state.saved.filter((item) => item.id !== view.id), view],
    dirty: false,
  };
}
export function removeView(state: ViewStoreState, id: string): ViewStoreState {
  return { ...state, saved: state.saved.filter((view) => view.id !== id) };
}
