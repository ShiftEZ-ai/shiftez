import type {Choice} from './dom.js';
type LocationRow={id:string;name?:string;display_name?:string;parent_id?:string|null;active?:boolean};
const labelOf=(row:LocationRow|undefined)=>row?.name||row?.display_name||'Unavailable record';

/** The visible location label used by every picker and rule summary. Cycles are treated as roots. */
export function locationPath(locations: readonly LocationRow[], id: string): string {
  const byId = new Map(locations.map(row => [String(row.id), row]));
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

/** Number of descendants below a location, with cycle protection. */
export function locationDescendantCount(locations: readonly LocationRow[], id: string): number {
  const children = new Map<string, string[]>();
  for (const row of locations) if (row.parent_id) {
    const key = String(row.parent_id);
    children.set(key, [...(children.get(key) || []), String(row.id)]);
  }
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

export function locationHint(locations: readonly LocationRow[], id: string): string {
  const count = locationDescendantCount(locations, id);
  return count ? `includes ${count} child location${count === 1 ? '' : 's'}` : '';
}

export function locationChoices(locations: readonly LocationRow[], includeInactive = true): Choice[] {
  return locations
    .filter(row => includeInactive || row.active !== false)
    .map(row => ({value: String(row.id), label: locationPath(locations, String(row.id)), hint: locationHint(locations, String(row.id))}))
    .sort((a, b) => a.label.localeCompare(b.label));
}
