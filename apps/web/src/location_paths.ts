import {byLabel,type Choice} from './dom.js';
type LocationRow={id:string;name?:string;display_name?:string;parent_id?:string|null;active?:boolean};
const labelOf=(row:LocationRow|undefined)=>row?.name||row?.display_name||'Unavailable record';

function locationsById(locations: readonly LocationRow[]) {
  return new Map(locations.map(row => [String(row.id), row]));
}

function pathFrom(byId: ReadonlyMap<string, LocationRow>, id: string): string {
  const parts: string[] = [];
  const seen = new Set<string>();
  let current: LocationRow | undefined = byId.get(String(id));
  while (current && !seen.has(String(current.id))) {
    seen.add(String(current.id));
    parts.unshift(labelOf(current));
    current = current.parent_id ? byId.get(String(current.parent_id)) : undefined;
  }
  return parts.join(' → ') || labelOf(current);
}

function childrenByParent(locations: readonly LocationRow[]) {
  const children = new Map<string, string[]>();
  for (const row of locations) if (row.parent_id) {
    const key = String(row.parent_id);
    const siblings = children.get(key);
    if (siblings) siblings.push(String(row.id));
    else children.set(key, [String(row.id)]);
  }
  return children;
}

function countBelow(children: ReadonlyMap<string, readonly string[]>, id: string): number {
  const seen = new Set<string>();
  const visit = (parent: string): number => {
    let count = 0;
    for (const child of children.get(parent) || []) if (!seen.has(child)) {
      seen.add(child);
      count += 1 + visit(child);
    }
    return count;
  };
  return visit(String(id));
}

function childHint(count: number): string {
  return count ? `includes ${count} child location${count === 1 ? '' : 's'}` : '';
}

/** The visible location label used by every picker and rule summary. Cycles are treated as roots. */
export function locationPath(locations: readonly LocationRow[], id: string): string {
  return pathFrom(locationsById(locations), id);
}

/** Number of descendants below a location, with cycle protection. */
export function locationDescendantCount(locations: readonly LocationRow[], id: string): number {
  return countBelow(childrenByParent(locations), id);
}

export function locationHint(locations: readonly LocationRow[], id: string): string {
  return childHint(locationDescendantCount(locations, id));
}

/** Share lookups only while preparing one list. Catalogues can change in place between openings. */
export function locationLabels(locations: readonly LocationRow[]) {
  let byId: Map<string, LocationRow> | undefined;
  let children: Map<string, string[]> | undefined;
  return {
    path: (id: string) => pathFrom(byId ??= locationsById(locations), id),
    hint: (id: string) => childHint(countBelow(children ??= childrenByParent(locations), id)),
  };
}

export function locationChoices(locations: readonly LocationRow[], includeInactive = true): Choice[] {
  const labels = locationLabels(locations);
  return locations
    .filter(row => includeInactive || row.active !== false)
    .map(row => ({value: String(row.id), label: labels.path(row.id), hint: labels.hint(row.id)}))
    .sort(byLabel);
}
