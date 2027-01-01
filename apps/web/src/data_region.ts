/** Only the server can say whether this organisation's assignment matches the deployment. */
import {badge,el} from './dom.js';
import type {OrganisationOverview} from './generated.js';

type Region=Pick<OrganisationOverview,'data_region'|'data_region_constraint'>;
export const DATA_REGION_LABEL='Data region';

// Gate the key for search and sorting as well as display, including with an older or unfamiliar response.
function regionInfo({data_region:key,data_region_constraint:constraint}:Region){
  if(constraint==='deployment_storage'&&typeof key==='string'&&key.trim())return {key,status:'Matches deployment'};
  const mismatch=constraint==='incompatible';
  return {key:null,mismatch,status:mismatch?'Deployment mismatch':'Unknown'};
}

export function dataRegionText(row:Region){
  const {key,status}=regionInfo(row);
  return key?key+' '+status:status;
}

export function dataRegionValue(row:Region,view:'settings'|'console'){
  const {key,status,mismatch}=regionInfo(row);
  if(key)return el('span',{class:'tag-row'},el('strong',{},key),badge(status));
  const action=mismatch?(view==='settings'?'Contact the platform operator.':'Check the deployment settings.'):'Refresh to check again.';
  return el('span',{class:'tag-row'},badge(status,mismatch?'err':'warn'),el('small',{},action));
}
