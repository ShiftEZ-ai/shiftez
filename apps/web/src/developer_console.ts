import {el,sectionHead} from './dom.js';
import {recentAgentCallsSection} from './agent_calls.js';

export function developerConsolePage(target:HTMLElement, opts:{zone:string;showCalls:boolean}){
  const resource=(name:string,href:string)=>el('a',{class:'button secondary',href,target:'_blank',rel:'noopener noreferrer'},name);
  target.append(el('section',{class:'panel'},sectionHead('Public API v1',''),
    el('div',{class:'actions'},
      resource('OpenAPI','/api/v1/openapi.json'),
      resource('JSON schemas','/api/v1/schemas.json'))));
  if(opts.showCalls)target.append(recentAgentCallsSection({zone:opts.zone}));
}
