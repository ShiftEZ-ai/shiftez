/** The new Schedule beside today's: the page (app.ts schedulePage) keeps its loading, checks, permissions and commands;
 *  this turns its view panel into the new look while `workbenchOn('schedule')`. */
import {weekView,type GridLook} from './planner_week.js';
import {choosePlace,peopleBench} from './wb_bench.js';
import {HEAD_ICON,hourIcon,iconTile,summaryNodes} from './wb_grid.js';
import {wbIcon} from './wb_icons.js';
import {loadStyle,workbenchOn} from './wb_switch.js';

const gridLook=():GridLook=>({
  heading:(toggle,by,open)=>toggle.prepend(wbIcon(open?'chevron-down':'chevron-right',14),iconTile(HEAD_ICON[by])),
  row:(head,hour)=>head.prepend(iconTile(hourIcon(hour))),
  summary:summaryNodes,
  under:peopleBench,fill:choosePlace,
});
/** Before each draw of the Schedule: the look its grids are drawn in. The first time, a promise for its stylesheet. */
export function dressSchedule(panel:HTMLElement):Promise<void>|null{
  const on=workbenchOn('schedule');
  weekView.look=on?gridLook():null;panel.classList.toggle('wb-schedule',on);
  return on?loadStyle('wb_schedule.css'):null;
}
