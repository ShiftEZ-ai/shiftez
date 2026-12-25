/** Configuration › Sign-in: how people sign in on this server — Rota passwords, the
 *  organisation's institutional provider, or both. One environment-wide setting on /api/admin/auth-config: saving takes a
 *  reason, a same-button confirm and the revision it was read at (a change made elsewhere meanwhile is refused, never
 *  overwritten); one step can be undone; the server audits every change. The client secret is write-only. */
import {formButton,alive,el,button,iconButton,field,check,select,sectionHead,note,notify,badge,ruleFacts,saveBar,confirmAction,byLabel,footerStatus,markSettingsSaved,settingsSavedAt,paintSettingsFooter,type Child} from './dom.js';
import {TERMS} from './terms.js';
import {get,background,request,sessionChanged} from './api.js';
import {watchChangedWhileEditing} from './changed_while_editing.js';
import {kindLabel} from './config_kinds.js';
import {SETTINGS,defOf} from './settings_defs.js';
import {numberControl,selectControl,settingRows,switchControl,textControl,type SettingControl} from './settings_rows.js';
import {historyButton} from './settings_history.js';
import {sayChanges,settingDiff,type Change} from './settings_changes.js';
import type {AuthConfigStatus,AuthConnectionResult,AuthInstitutionalBinding} from './generated.js';

type Mode=NonNullable<AuthConfigStatus['mode']>;
const MODES:{value:Mode;label:string}[]=[
  {value:'password_only',label:'Password only'},{value:'institutional_only',label:'Institutional only'},{value:'both',label:'Password and institutional'}];
const list=(text:string)=>text.split(/[\s,]+/).filter(Boolean);
const put=(path:string,body:unknown,method='PUT')=>request<AuthConfigStatus>(path,{method,body:JSON.stringify(body)});

/** `setLeave` is the page's dirty-close guard, scoped by the caller to this render. */
export async function signInConfigPage(target:HTMLElement,setLeave:(dirty:(()=>boolean)|null)=>void){
  let s:AuthConfigStatus;
  try{s=await get<AuthConfigStatus>('/api/admin/auth-config');}
  // Once several organisations share these settings, only the platform operator changes them (the server says so).
  catch(e){if((e as {status?:number}).status!==403)throw e;target.append(note((e as Error).message,'info'));return;}
  // People with a sign-in here, for linking them to their institutional subject. Unread: links are shown by ID only.
  const identities=await get<{identities?:{id:string;display_name?:string}[]}>('/api/access').then(a=>a.identities||[]).catch(e=>{if(sessionChanged(e))throw e;return [];});
  // The page draws straight into its Configuration pane, like every section: the shared head is the pane's own.
  const host=target,savedKey=(st:AuthConfigStatus)=>'sign_in:'+st.revision;
  const footText=el('span',{class:'muted'}),foot=footerStatus(footText);

  function draw(){
    setLeave(null);
    const conflict=el('div',{}),revision=s.revision;
    const stale=watchChangedWhileEditing({slot:conflict,what:'sign-in settings',scopes:['settings','access'],
      reload:async()=>{setLeave(null);s=await get<AuthConfigStatus>('/api/admin/auth-config');if(alive(host))draw();},
      check:async()=>(await background<AuthConfigStatus>('/api/admin/auth-config')).revision!==revision});
    const d=(k:string)=>defOf('sign_in',k),own=(c:SettingControl)=>({c,input:c.named as HTMLInputElement});
    const text=(k:string,value:unknown,more:Record<string,unknown>={})=>own(textControl(d(k),value,{required:false,spellcheck:false,autocomplete:'off',...more}));
    const enabled=own(switchControl(d('institutional_enabled'),!!s.institutional_enabled)),mode=own(selectControl(d('mode'),s.mode||'password_only',MODES));
    const rememberDays=own(numberControl(d('remember_me_days'),s.remember_me_days??30,{min:1,max:90}));
    const issuer=text('issuer',s.issuer,{type:'url'}),discovery=text('discovery_url',s.discovery_url,{type:'url'}),client=text('client_id',s.client_id,{maxLength:255});
    // Write-only: never filled in. Typed replaces; left blank keeps; "Remove saved secret" clears. Its value is never said.
    const secret=text('client_secret','',{type:'password',autocomplete:'new-password',disabled:!s.key_configured});secret.c.say=v=>v?'New value':'Unchanged';
    const clearSecret=s.client_secret_set?check('Remove saved secret'):null;
    const scopes=text('scopes',(s.scopes||['openid','profile','email']).join(' ')),domains=text('allowed_domains',(s.allowed_domains||[]).join(', ')),hosts=text('allowed_hosts',(s.allowed_hosts||[]).join(', '));
    const userClaim=text('username_claim',s.username_claim||'preferred_username'),emailClaim=text('email_claim',s.email_claim||'email'),groupsClaim=text('groups_claim',s.groups_claim||'groups');

    // Linked accounts: an explicit person ↔ institutional subject pair; nothing is matched by email or name.
    const people=identities.map(i=>({value:i.id,label:i.display_name||i.id})).sort(byLabel);
    for(const b of s.institutional_bindings||[])if(!people.some(p=>p.value===b.identity_id))people.push({value:b.identity_id,label:b.identity_id});
    // Links are bound to an issuer: a saved link whose issuer is not the one above is confirmed for it explicitly
    // (a new link takes the issuer above).
    const rows=el('div',{class:'sign-in-links'}),links=new Map<HTMLElement,{saved:string|null;confirm:ReturnType<typeof check>}>();
    const addRow=(b?:AuthInstitutionalBinding)=>{
      const who=select('Person',people,b?.identity_id||''),subject=field('Institutional subject','text',b?.subject||'',{required:true,maxLength:255,spellcheck:false,autocomplete:'off'});
      const saved=b?b.issuer||'':null,confirm=check('Confirm for the new issuer');
      const row=el('div',{class:'sign-in-link'},who.wrap,subject.wrap);
      row.append(iconButton('Remove link','trash',()=>{row.remove();links.delete(row);changed();}));
      if(saved!==null)row.append(el('div',{class:'sign-in-link-issuer'},el('small',{class:'muted'},'Issuer: ',el('code',{class:'mono'},saved||'none')),confirm.wrap));
      links.set(row,{saved,confirm});rows.append(row);return row;};
    (s.institutional_bindings||[]).forEach(b=>addRow(b));
    const addLink=button('Add link',()=>{addRow().querySelector('select')?.focus();changed();},'secondary small');

    const copy=iconButton('Copy redirect URI','copy',async()=>{try{await navigator.clipboard.writeText(s.redirect_uri);notify('Redirect URI copied.');}catch{notify('Copying is blocked here. The redirect URI is '+s.redirect_uri,'info');}});
    const facts:[string,Child][]=[
      ['Redirect URI',el('span',{class:'sign-in-uri'},el('code',{class:'mono'},s.redirect_uri),copy)],
      ['Client secret',s.client_secret_set?badge('Set','ok'):badge('Not set','neutral')],
      ['Encryption key',s.key_configured?badge('Configured','ok'):badge('Not configured','warn')]];
    const result=el('div',{'aria-live':'polite'});
    const test=button('Test connection',async()=>{result.replaceChildren();
      try{const {ok,message}=await request<AuthConnectionResult>('/api/admin/auth-config/test-connection',{method:'POST',body:JSON.stringify({expected_revision:s.revision})});
        result.replaceChildren(note(message,ok?'success':'error'));}
      catch(e){if(sessionChanged(e)||stale.refused(e))return;result.replaceChildren(note((e as Error).message,'error',e));}},'secondary',
      {disabled:!s.issuer||!s.client_id,why:'Save an issuer and client ID first.'});
    const settings=settingRows('sign_in',{},[['institutional_enabled',enabled.c],['mode',mode.c],['remember_me_days',rememberDays.c],
      ['issuer',issuer.c],['discovery_url',discovery.c],['client_id',client.c],['client_secret',secret.c,{link:clearSecret?.wrap}],['scopes',scopes.c],
      ['username_claim',userClaim.c],['email_claim',emailClaim.c],['groups_claim',groupsClaim.c],['allowed_domains',domains.c],['allowed_hosts',hosts.c]],
      {[d('issuer').group!]:el('div',{class:'sign-in-lead'},
        ...(!s.key_configured?[note('The client secret cannot be saved until whoever runs the server sets FMUC_DATA_KEY.','warning')]:[]),
        ruleFacts(facts),el('div',{class:'actions'},test),result)});
    const groups=settings.panel(),form=el('form',{class:'settings-rows',novalidate:true},groups);
    groups.append(el('section',{class:'set-group','aria-labelledby':'sign-in-linked'},el('h3',{id:'sign-in-linked'},SETTINGS.sign_in.institutional_bindings.label),
      el('div',{class:'set-card sign-in-linked'},rows,el('div',{class:'actions'},addLink))));
    // Everything below the first group belongs to the provider.
    const [first,...provider]=[...groups.children] as HTMLElement[],methodRow=first.querySelector<HTMLElement>('[data-setting=mode]')!;
    const save=button('Save',()=>{if(!form.reportValidity())return;
      confirmAction('Save sign-in settings','Takes effect for the next sign-in.',async reason=>{
        try{apply(await put('/api/admin/auth-config',{expected_revision:s.revision,confirmed:true,reason,...values()}),'Sign-in settings saved.');}
        catch(e){if(!stale.refused(e))throw e;}},'Save',settingDiff(edits()),false,true);},'primary',{disabled:true,why:TERMS.nothingChanged});
    const undo=s.can_undo?formButton('Undo last change',()=>confirmAction('Undo the last sign-in change','The settings before it come back, with the client secret they had.',async reason=>{
      try{apply(await put('/api/admin/auth-config/undo',{expected_revision:s.revision,confirmed:true,reason},'POST'),'Last sign-in change undone.');}
      catch(e){if(!stale.refused(e))throw e;}},'Undo',undefined,false,true),'secondary'):null;

    function values(){
      const on=enabled.input.checked;
      return {institutional_enabled:on,mode:on?mode.input.value as Mode:'password_only' as Mode,remember_me_days:Number(rememberDays.input.value),
        issuer:issuer.input.value.trim(),discovery_url:discovery.input.value.trim(),client_id:client.input.value.trim(),
        scopes:list(scopes.input.value),username_claim:userClaim.input.value.trim(),email_claim:emailClaim.input.value.trim(),groups_claim:groupsClaim.input.value.trim(),
        allowed_domains:list(domains.input.value),allowed_hosts:list(hosts.input.value),
        institutional_bindings:[...links].map(([r,{saved,confirm}])=>({identity_id:r.querySelector('select')!.value,subject:r.querySelector<HTMLInputElement>('input[type=text]')!.value.trim(),
          issuer:saved===null||confirm.input.checked?issuer.input.value.trim():saved})),
        // Omitted keeps the saved secret; an empty string clears it.
        ...(clearSecret?.input.checked?{client_secret:''}:secret.input.value?{client_secret:secret.input.value}:{})};
    }
    /** What shows: the provider only once institutional sign-in is on; the method only then (else password only). */
    function sync(){const on=enabled.input.checked;for(const g of provider)g.hidden=!on;methodRow.hidden=!on;settings.sync();
      for(const f of [issuer,client])f.input.required=on;
      for(const {saved,confirm} of links.values()){const differs=saved!==null&&saved!==issuer.input.value.trim();confirm.wrap.hidden=!differs;confirm.input.required=on&&differs;}secret.input.disabled=!s.key_configured||!!clearSecret?.input.checked;}
    const paintFooter=()=>paintSettingsFooter(footText,!save.disabled,[(s as {updated_at?:string|null}).updated_at,settingsSavedAt(savedKey(s))]);
    // A link's own fields (who, subject, confirm) read as one change to the linked accounts.
    const linked=()=>JSON.stringify([...links.keys()].map(r=>[...r.querySelectorAll<HTMLInputElement|HTMLSelectElement>('input,select')].map(c=>c instanceof HTMLInputElement&&c.type==='checkbox'?c.checked:c.value)));
    const linksWere=linked(),linksCount=links.size;
    const edits=():Change[]=>[...settings.changes(),...(clearSecret?.input.checked?[{label:d('client_secret').label,was:'Set',now:'Removed'}]:[]),...(linked()===linksWere?[]:[{label:SETTINGS.sign_in.institutional_bindings.label,was:`${linksCount} linked`,now:links.size===linksCount?'Changed':`${links.size} linked`}])];
    function changed(){sayChanges(save,edits());if(save.disabled){test.disabled=!s.issuer||!s.client_id;sync();paintFooter();return;}test.disabled=true;test.dataset.tip='Save first: the test uses the saved settings.';sync();paintFooter();}
    form.addEventListener('input',changed);form.addEventListener('change',changed);
    form.addEventListener('submit',e=>{e.preventDefault();save.click();});
    setLeave(()=>!save.disabled);sync();paintFooter();
    const keepFoot=!foot.parentElement||foot.parentElement===host;
    host.replaceChildren(sectionHead(kindLabel('sign_in'),'',undo,historyButton('sign_in',{dirty:()=>!save.disabled,
      done:async()=>{setLeave(null);s=await get<AuthConfigStatus>('/api/admin/auth-config',{fresh:true});if(alive(host))draw();}})),conflict,form,saveBar(save,()=>draw()),...(keepFoot?[foot]:[]));
  }
  function apply(next:AuthConfigStatus,message:string){s=next;markSettingsSaved(savedKey(next),(next as {updated_at?:string|null}).updated_at);if(host.isConnected)draw();notify(message);}
  draw();
}
