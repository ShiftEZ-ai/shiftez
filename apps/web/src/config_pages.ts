/** Configuration, Programmes, Access and System: core pages loaded on first visit (page_code.ts).
 *  Self-contained heavy sub-pages (Branding, Auto-schedule, Scheduling groups, AI, Integrations, Sign-in,
 *  Notifications, Connected agents, Rotation board, Leave allowances, Review routes, Staff import, Bulk editor)
 *  load on demand via their own lazy loaders in page_code.ts so cold Configuration never pulls in Schedule or Forms. */
import type {Context} from './forms.js';

export {departmentSection,organisationSection,displaySection,sessionsSection} from './settings_pages.js';
export {historyButton} from './settings_history.js';
export {probeAdminAgentGrants,recentAgentCallsSection} from './agent_calls.js';
export {tagsPage} from './tags.js';
export {recurringSessions} from './recurring_sessions.js';
export {timesOfDayPage} from './times_of_day.js';
export {dateSetColumns,dateSetDates,entrySummary,importDateSet,copyDateSet,loadUpcoming} from './date_sets.js';
export {labelBody} from './label_editor.js';
export {accessPage,type AccessHost} from './access_page.js';
export {linkDialog,inviteDialog,onboardingPanel,accessPeopleEmptyState,orderSignInIdentities,signInStatusRank,signInCell,signInDetailsText,signInPersonText} from './accounts.js';

/** The protected-time rule made from an academic calendar entry (the newest one not retired), if any. */
export const protectedTimeRule=(ctx:Context,entryId:string)=>(ctx.catalogues.policies||[])
  .filter(p=>p.definition?.calendar_entry_id===entryId&&p.status!=='retired')
  .sort((a,b)=>String(b.created_at||'').localeCompare(String(a.created_at||'')))[0];
