import type {OpeningImpact} from './generated.js';

export const openingActions:Record<OpeningImpact['action'],string>={close:'Close',reopen:'Reopen',review:'Held for review',unchanged:'Unchanged'};
export const openingReasons:Record<OpeningImpact['reasons'][number],string>={
  ASSIGNMENT_FIXED:'Fixed assignment',ASSIGNMENT_LOCKED:'Locked',SERIES_MODIFIED:'Session edited',
  SERIES_LINEAGE_UNKNOWN:'Original recurring session unknown',SERIES_CHANGED:'Recurring session changed',
  OTHER_CLOSURE:'Another closure applies',APPROVAL:'Approval in place',EXCEPTION:'Exception',
  CLOSURE_DISALLOWED_BY_POLICY:'Policy prevents closure',REOPEN_UNSAFE:'Cannot safely reopen',CALENDAR_CLOSED:'Outside opening hours',
};
