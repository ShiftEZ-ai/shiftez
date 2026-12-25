/** The new Schedule beside today's: the page (app.ts schedulePage) keeps its loading, checks, permissions and commands;
 *  this turns its view panel into the new look while `workbenchOn('schedule')`. */
import {weekView} from './planner_week.js';
import {gridLook} from './wb_grid.js';
import {loadStyle,workbenchOn} from './wb_switch.js';

/** Before each draw of the Schedule: the look its grids are drawn in. The first time, a promise for its stylesheet. */
export function dressSchedule(panel:HTMLElement):Promise<void>|null{
  const on=workbenchOn('schedule');
  weekView.look=on?gridLook():null;panel.classList.toggle('wb-schedule',on);
  return on?loadStyle('wb_schedule.css'):null;
}
