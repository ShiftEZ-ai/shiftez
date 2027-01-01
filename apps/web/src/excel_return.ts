import {segmented} from './dom.js';

/** The current Schedule supplies the initial workbook type. Switching is always an explicit choice. */
export function excelReturnPicker(selected:'published'|'draft',switchMode:()=>void){
  return segmented('Workbook type',[['published','Published rota'],['draft','Draft grid']],selected,switchMode,{activation:'manual'});
}
