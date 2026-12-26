// The dates a limit counts, as fields: shared by a rule's own settings and by the bulk change of several rules.
import {el,check,field} from './dom.js';
import {dateRange,dateValue,lastDayIncluded} from './date_picker.js';
import {settingWords} from './rule_words.js';
import type {RuleLine} from './generated.js';
import type {CountingWindow} from './rule_catalogue.js';

export const DUTY_RUN_HELP='A run ends only with a limit on days in a row.';
export const SETTING_HELP:Record<string,string>={continuity:'The same lead: one person leads from start to end. Hand over: people present for part of the duty may each lead their part.',repeat:'With no counting end, counting follows the line’s Valid dates.',window_anchor_on:'Blocks repeat from this date. Empty: from the first counting date.',prorate_department_days:'Someone in the department for part of the period gets a matching share of the number.',
  proration_basis:'Rotation weekdays use the rotation clinic’s opening days, or department days if the clinic has no calendar. Countable session days use the dates of matching sessions; eligible duty days count only days with sessions the person is eligible for.',
  proration_weekdays:'Limit proration to these weekdays within the department calendar. Empty uses every working day.',
  workload_mode:'Exact regular workload sets one mandatory amount as both at-least and at-most (regular work only, overtime excluded).',
  proration_bounds:'Choose which bounds scale in partial or leave-shortened periods. Empty keeps the default (minimums and targets scale up; maximums stay whole).',
  exclude_fixed_schedule:'Leave people with fixed recurring sessions out of this fair-share redistribution. Their own workload rules and safety checks still apply.',
  reference_days:'Someone in the department this many days gets the whole number.',rounding:'How a part share becomes a whole number.',
  window_days:'Used when counted over any run of days.',run_days:DUTY_RUN_HELP,balance_window_days:'Used when balanced over any run of days.',period_days:'Days or months back, not both.',period_months:'Days or months back, not both.',
  leave_buffer_days:'Also keep this many days free before and after leave.',overflow_maximum:'Places allowed above the number, for the ranks below.',
  series_length:'Days in a row of these duties before the days off.',priority:'Higher is chosen first for a session.',session_priority:'Higher fills matching sessions earlier.',
  order_scope:'Enforce mandatory fill order within each location separately, or across all locations in the department for the same week.',
  alternation_unit:'Whole day keeps AM and PM sessions on the same local day with one person and counts them as one turn.',
  sequence_starts_on:'Optional start date anchoring the alternating sequence.',
  lead_only:'On: alternate who is named team lead. Off: alternate who is assigned to the clinic or duty.',
  priority_groups:'Optional rank or tag tiers; only the highest tier with an eligible available person competes.',
  overtime_priority:'Higher is offered overtime first.',volunteer_required:'On: only within the person’s approved Available for overtime request. Off: whenever they are free.',balance_weight:'How much the balance counts against other preferences.',balance_target_share:'For example 0.5: half the duties in that mode.',
  share_adjustment:'A percentage of a fair share (50% is half), or an amount more or less than it in the rule’s unit.',
  tolerance_percent:'Being this close to the aim costs nothing.',tolerance_units:'The leeway is never smaller than this, in the rule’s unit. Empty: 1 (4 for hours).',
  credit_conditions:'These people count only when enough others who always count are on the same duty.',credit_minimum_others:'Set together with the people above; 0 turns it off.',
  selection_order:'Only the first group with someone available counts. None: everyone counts.',selection_period:'Each week keeps one group for all its duties.',
  overtime_extension_days:'With overtime, a run may go this many days past the limit. 0 turns it off.',
  weight:'How much this goal counts against other goals; 1 is usual.',optimize_greedy:'The basic scheduler weighs this goal too.',
  within:'Needed for a share; the duties each person should do this share of.',partners:'Needed when it counts duties shared with a partner: who the partners are (for example supervisors).',target_share:'For example 0.5: half of each person’s duties.',distribution_period:'Used for spread and pair limits.'};
export function validEditor(l:Pick<RuleLine,'starts_on'|'ends_on'>,label='Valid'){
  const from=field('From','date',l.starts_on||''),until=field('Last day (included)','date',l.ends_on||'');lastDayIncluded(until.input);
  return {node:dateRange(label,from,until),read:()=>({starts_on:dateValue(from.input)||null,ends_on:dateValue(until.input)||null})};
}
export function countingWindowEditor(now:CountingWindow,keep=false){
  const block=validEditor({starts_on:now.starts_on,ends_on:now.ends_on},'Counting dates');
  const anchor=field(settingWords('block_quota','window_anchor_on'),'date',now.anchor_on||'');
  anchor.wrap.append(el('small',{class:'hint'},SETTING_HELP.window_anchor_on));
  const repeat=check(settingWords('block_quota','repeat'),!!now.repeat,SETTING_HELP.repeat+(keep?' Mixed (–): each line keeps its own.':''));
  if(keep)repeat.input.indeterminate=true;
  const read=()=>{const b=block.read(),out:Record<string,unknown>={};
    if(b.starts_on)out.starts_on=b.starts_on;if(b.ends_on)out.ends_on=b.ends_on;if(dateValue(anchor.input))out.window_anchor_on=dateValue(anchor.input);
    if(!repeat.input.indeterminate)out.repeat=repeat.input.checked;return out;};
  return {block,anchor,repeat,read,node:el('div',{class:'rc-lp-grid rc-counts'},block.node,anchor.wrap,repeat.wrap,
    ...(keep?[el('small',{class:'hint'},'Empty fields keep each line’s own.')]:[]))};
}
