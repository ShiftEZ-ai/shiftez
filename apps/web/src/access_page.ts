/** Access & approvals › People & roles and › Role history. Loaded on first visit via page_code.ts (configCode). */
import {accessPeopleEmptyState,inviteDialog,linkDialog,onboardingPanel,orderSignInIdentities,signInCell,signInDetailsText,signInPersonText,signInStatusRank} from './accounts.js';
import {ApiError,command,get,readOutcome} from './api.js';
import type {BulkAction} from './bulk.js';
import {dateRange,dateValue,lastDayIncluded,lastIncludedDate} from './date_picker.js';
import {CAPABILITY,area,button,check,confirmAction,dateUnits,departmentToday,el,field,formButton,formDialog,formatDate,formatTime,note,notify,plural,readFailed,roleForCapability,roleLabel,sectionHead,select,showDialog,statusBadge,statusLabel,viewOnlyBadge,withIcon,type Choice,type Permission,type RoleName} from './dom.js';
import {activeOn,peopleChoices} from './form_facts.js';
import type {Context} from './forms.js';
import {INSTALLATION_ADMIN_ROLE,ROLE_NAMES,type AccountTestClassification,type AuthConfig} from './generated.js';
import {runBulk} from './openers.js';
import {fullNameOf} from './person_label.js';
import {grantOverlap} from './planner_logic.js';
import {grantRefusal,inviteRefusal} from './role_grants.js';
import {dataTable,type RowAction} from './table_view.js';
import {TERMS} from './terms.js';
import type {Catalogues,Me,Row} from './types.js';

export type AccessHost={
  me:()=>Me;
  ctx:()=>Context;
  permits:(...caps:string[])=>boolean;
  may:(p:Permission)=>boolean;
  zone:()=>string;
  rows:(kind:string)=>Row[];
  refresh:()=>Promise<void>;
  retryRefresh:()=>Promise<void>;
  navigate:(path:string)=>void;
};

export const ROLE_ORDER:readonly string[]=[roleForCapability(CAPABILITY.ADMIN),roleForCapability(CAPABILITY.COORDINATOR),roleForCapability(CAPABILITY.APPROVER),roleForCapability(CAPABILITY.CREDENTIALER),roleForCapability(CAPABILITY.PROGRAMME_LEAD),roleForCapability(CAPABILITY.STAFF),roleForCapability(CAPABILITY.AUDITOR),roleForCapability(CAPABILITY.BILLING),INSTALLATION_ADMIN_ROLE,roleForCapability(CAPABILITY.OPERATOR)];

/** Access & approvals › People & roles (who signs in, their roles) or › Role history (every grant). */
export async function accessPage(target:HTMLElement,data:Promise<Row>,tab:'people'|'history',host:AccessHost){
  const {ctx,permits,may,zone,rows,refresh,retryRefresh,navigate}=host;
  const me=host.me();
  const access=await data;const identities:Row[]=access.identities;
  const accounts:Record<string,Row>=access.accounts||{};
  const admin=permits(CAPABILITY.ADMIN),fullAccess=admin||may('access.system_roles');
  const today=departmentToday();
  const live=(b:Row)=>activeOn(b,today),unended=(b:Row)=>!b.revoked&&(!b.ends_on||b.ends_on>today);
  const grantState=(b:Row)=>b.revoked?'Revoked':live(b)?'Current':b.starts_on>today?'Scheduled':'Ended';
  // Who gives or revokes a role comes from the server permission contract.
  const manages=(r:RoleName)=>!grantRefusal(r,me.roles);
  const canManageRoles=admin||ROLE_NAMES.some(r=>manages(r));
  const activePeople=async()=>(await get<Catalogues>('/api/catalogues?include=people',{fresh:true})).people;
  const openInvite=async()=>inviteDialog(peopleChoices(ctx(),await activePeople()),refresh,roleChoices(ROLE_NAMES,inviteRefusal));
  const emptySpec=accessPeopleEmptyState({admin,accountsEnabled:!!access.accounts_enabled});
  const invite=admin&&access.accounts_enabled?button('Invite person',openInvite,'primary'):null;
  // A kept reply can predate a change to the mode checked by the onboarding preview.
  const signIn=tab==='people'&&admin&&access.accounts_enabled
    ?await readOutcome(()=>get<AuthConfig>('/auth/config',{fresh:true})):null;
  const mode=signIn?.status==='loaded'?signIn.data.mode:undefined;
  const staffPasswords=mode==='password_only'||mode==='both';
  const onboard=staffPasswords?button('Onboard staff',async()=>onboardingPanel(await activePeople(),new Set(identities.map(i=>i.person_id).filter(Boolean)),refresh),'secondary'):null;
  const modeFailure=signIn&&!staffPasswords&&mode!=='institutional_only'
    ?readFailed('the sign-in mode for staff onboarding',signIn.status==='unavailable'?signIn.error:undefined,retryRefresh):null;
  const addInstitutional=!admin?null:formButton('Add institutional sign-in',institutionalSignIn,access.accounts_enabled?'secondary':'primary',access.accounts_enabled?{}:{'data-tip':'Invitations are off on this server; institutional sign-in still works.'});
  async function institutionalSignIn(){
    const cfg=access.institutional_provider;
    if(!cfg?.issuer){showDialog('Institutional sign-in is not set up','',(body,close)=>body.append(note('This server has no institutional sign-in provider yet, so no one can be added this way.'+(may('access.installation_admin')?'':' An installation administrator sets this up.'),'warning'),
      ...(may('access.installation_admin')?[el('div',{class:'actions'},button('Open sign-in settings',()=>{close();navigate('configuration/sign_in');},'primary'))]:[])));return;}
    const choices=peopleChoices(ctx(),await activePeople());
    formDialog('Add an institutional sign-in','Type the user ID exactly as your organisation’s identity service gives it. The sign-in has no access until it is given a role.',form=>{
    const issuer=field('Sign-in provider','url',cfg.issuer!,{required:true,readonly:true}),subject=field('User ID (subject)','text','',{required:true}),display=field('Name shown in the app','text','',{required:true}),person=select('Their staff profile',choices,'',false,'None (not on rotas)'),reason=area('Reason');reason.input.required=true;
    const test=check('Test account');
    form.append(issuer.wrap,...(!cfg.enabled?[note('Institutional sign-in is switched off in the sign-in settings: this person can sign in once it is on.','info')]:[]),subject.wrap,display.wrap,person.wrap,test.wrap,reason.wrap);return async()=>{await command('identity.bind',{issuer:cfg.issuer,subject:subject.input.value,display_name:display.input.value,person_id:person.input.value||null,is_test:test.input.checked,reason:reason.input.value});await refresh();};
  });}
  // Every role of the contract, in this page's order; one this person may not give is shown disabled with why (maintenance).
  const roleChoices=(roles:readonly RoleName[],refusal=grantRefusal):Choice[]=>[...roles].sort((a,b)=>ROLE_ORDER.indexOf(a)-ROLE_ORDER.indexOf(b))
    .map(r=>{const why=refusal(r,me.roles);return {value:r,label:roleLabel(r),...(why?{disabled:true,hint:why}:{})};});
  // One row per person: how they sign in, which roles they hold now (chips, revocable in place) and whether sign-in is enabled.
  // The one Give a role form, for one person (their row action) or several (select them, then Give a role).
  const roleForm=(form:HTMLFormElement,roles:Choice[])=>{
    const role=select('Role',roles),start=field('From','date',today,{required:true}),end=field('Until (included, optional)','date'),reason=area('Reason');
    reason.input.required=true;lastDayIncluded(end.input);role.wrap.classList.add('span-2');form.append(role.wrap,dateRange('Dates',start,end),reason.wrap);
    return {role:role.input,from:start.input,until:end.input,reason:reason.input};};
  // A role held from today with no end is not offered again; any other is checked against the chosen dates on save.
  const giveRole=(who:Row)=>formDialog('Give a role to '+who.display_name,'',form=>{
    const held=(r:string)=>access.bindings.filter((b:Row)=>b.identity_id===who.id&&b.role===r);
    const f=roleForm(form,roleChoices(ROLE_NAMES.filter(r=>grantOverlap(held(r),today,null)!=='covered')));
    return async()=>{const from=dateValue(f.from),until=dateValue(f.until)||null,clash=grantOverlap(held(f.role.value),from,until);
      if(clash)throw new Error(clash==='covered'?`${who.display_name} already has the ${roleLabel(f.role.value)} role for these dates.`
        :`${who.display_name} has a ${roleLabel(f.role.value)} grant overlapping these dates. Check Role history and choose a period that does not overlap.`);
      await command('role.grant',{identity_id:who.id,role:f.role.value,starts_on:from,ends_on:until,reason:f.reason.value}).catch(e=>{
        if(e instanceof ApiError&&e.code==='DUPLICATE_ROLE')throw new Error(`${who.display_name} already has the ${roleLabel(f.role.value)} role for some of these dates: someone else has just given it. Close this form to see it.`);throw e;});
      notify(`${roleLabel(f.role.value)} role given to ${who.display_name}.`);await refresh();};
  },'Give role');
  // The person a sign-in acts as (own duties, requests, swaps, calendar): linked, changed or removed, with Undo.
  const linkPerson=async(who:Row)=>{
    const current=String(who.person_id||''),choices:Choice[]=peopleChoices(ctx(),await activePeople());
    // Keep an existing out-of-scope link selected until the admin chooses to replace or remove it.
    if(current&&!choices.some(c=>c.value===current)){
      choices.unshift({value:current,label:fullNameOf(rows('people').find(p=>p.id===current)),disabled:true});
    }
    formDialog((current?'Change the person linked to ':'Link a person to ')+who.display_name,'',form=>{
      const person=select('Their staff profile',choices,current,false,'None (not on rotas)'),reason=area('Reason');
      reason.input.required=true;form.append(person.wrap,reason.wrap);
      return async()=>{await command('identity.link_person',{person_id:person.input.value||null,reason:reason.input.value},who.id,who.revision);await refresh();};
    });
  };
  // Keep the index local to this People table. Role history and bulk actions still use the full response.
  const bindingsByIdentity=new Map<string,Row[]>();
  if(tab==='people')for(const b of access.bindings){
    const id=b.identity_id,bindings=bindingsByIdentity.get(id);
    if(bindings)bindings.push(b);else bindingsByIdentity.set(id,[b]);
  }
  const rolesOf=(i:Row)=>bindingsByIdentity.get(i.id)?.filter(unended)??[];
  // Removing a role is a row action (never a small × on the chip) that acts at once with Undo in its message; your own
  // asks twice (same-button confirm): without it you may not be allowed to give it back.
  // Your own last Admin role is not offered: removing it would lock you out of this page.
  const removeRoles=(i:Row):RowAction[]=>{const held=rolesOf(i).filter((b:Row)=>manages(b.role)),self=i.id===me.identity_id;
    return held.filter((b:Row)=>!(self&&b.role===roleForCapability(CAPABILITY.ADMIN)&&held.filter((x:Row)=>x.role===roleForCapability(CAPABILITY.ADMIN)).length<=1)).map((b:Row)=>({label:`Remove ${roleLabel(b.role)} role`,icon:'close' as const,danger:true,armed:self,
      run:async()=>{await command('role.revoke',{reason:'Role removed in People & roles'},b.id,b.revision);notify(`${roleLabel(b.role)} role removed from ${i.display_name}. It ends on their next request.`);await refresh();}}));};
  // Bulk: never your own identity (self-grants and self-disable are refused anyway).
  const others=identities.filter(i=>i.id!==me.identity_id);
  const accessActions=(all:string[])=>{const ids=all.filter(id=>id!==me.identity_id);
    const picked=others.filter(i=>ids.includes(i.id)),held=[...new Set(access.bindings.filter((b:Row)=>ids.includes(b.identity_id)&&unended(b)&&manages(b.role)).map((b:Row)=>String(b.role)))];
    return [
      {label:'Give a role',icon:'plus',run:(i:string[],d:()=>void)=>formDialog(`Give a role to ${plural(i.length,'person','people')}`,'',form=>{
        const {role:roleInput,from:start,until:end,reason}=roleForm(form,roleChoices(ROLE_NAMES.filter(r=>r!==roleForCapability(CAPABILITY.ADMIN)))),role={input:roleInput};
        return async()=>{const from=dateValue(start),until=dateValue(end)||null;
          if(until&&until<=from)throw new Error('The last included day must be on or after the first day.');
          const targets=others.filter(p=>i.includes(p.id)&&!p.disabled),grant:string[]=[],covered:string[]=[],conflicts:string[]=[];
          if(!targets.length)throw new Error('Select another person with sign-in enabled.');
          for(const p of targets){const clash=grantOverlap(access.bindings.filter((b:Row)=>b.identity_id===p.id&&b.role===role.input.value),from,until);
            if(clash==='covered')covered.push(p.id);else if(clash)conflicts.push(String(p.display_name||'Unnamed account'));else grant.push(p.id);}
          if(conflicts.length)throw new Error(`No roles were granted. These people have grants overlapping those dates: ${conflicts.join(', ')}. Check Role history and choose a non-overlapping period.`);
          const excluded=i.length-targets.length,summary=[covered.length?`${plural(covered.length,'person','people')} already ${covered.length===1?'has':'have'} access for the whole period.`:'',excluded?`${plural(excluded,'selection')} skipped (your own account or disabled sign-in).`:''].filter(Boolean).join(' ');
          if(!grant.length){notify('No changes. '+summary,'info');d();return;}
          await runBulk({collection:'roles',noun:['role','roles'],message:n=>`Role granted to ${plural(n,'person','people')}.`+(summary?' '+summary:''),onDone:async()=>{d();await refresh();},
            body:{item_kind:'role.grant',common:{role:role.input.value,starts_on:from,ends_on:until},items:grant.map(id=>({payload:{identity_id:id}})),reason:reason.value}});};
      },'Give role')},
      ...(held.length?[{label:'Revoke role',icon:'close' as const,run:(i:string[],d:()=>void)=>formDialog(`Revoke a role from ${plural(i.length,'person','people')}`,'Takes effect on their next request. The audit log keeps the record.',form=>{
        const role=select('Role to revoke',held.map(r=>({value:String(r),label:roleLabel(String(r))}))),reason=area('Reason');reason.input.required=true;reason.input.minLength=3;form.append(role.wrap,reason.wrap);
        return async()=>{const targets=access.bindings.filter((b:Row)=>ids.includes(b.identity_id)&&i.includes(b.identity_id)&&b.role===role.input.value&&unended(b));
          await runBulk({collection:'roles',noun:['role','roles'],destructive:true,verb:'Revoke',message:n=>`Role revoked for ${plural(n,'person','people')}.`,onDone:async()=>{d();await refresh();},
            body:{item_kind:'role.revoke',items:targets.map((b:Row)=>({target_id:b.id,expected_revision:b.revision})),reason:reason.input.value}});};
      },'Revoke role')}]:[]),
      ...(admin&&picked.some(i=>!i.disabled)?[{label:TERMS.disableSignIn,icon:'lock' as const,danger:true,run:(i:string[],d:()=>void)=>confirmAction(`Disable sign-in for ${plural(i.length,'person','people')}`,'Their sessions lose access on the next request. You can enable sign-in again later.',async reason=>{
        const targets=others.filter(x=>i.includes(x.id)&&!x.disabled);await runBulk({collection:'identities',noun:['account','accounts'],destructive:true,verb:'Disable sign-in for',message:n=>`Sign-in disabled for ${plural(n,'person','people')}.`,onDone:async()=>{d();await refresh();},
          body:{item_kind:'identity.disable',items:targets.map(x=>({target_id:x.id,expected_revision:x.revision})),reason}});},TERMS.disableSignIn)}]:[]),
      ...(admin&&picked.some(i=>i.disabled)?[{label:TERMS.enableSignIn,icon:'check' as const,run:(i:string[],d:()=>void)=>confirmAction(`Enable sign-in for ${plural(i.length,'person','people')}`,'They can sign in again with the access roles they still hold.',async reason=>{
        const targets=others.filter(x=>i.includes(x.id)&&x.disabled);await runBulk({collection:'identities',noun:['account','accounts'],message:n=>`Sign-in enabled for ${plural(n,'person','people')}.`,onDone:async()=>{d();await refresh();},
          body:{item_kind:'identity.enable',items:targets.map(x=>({target_id:x.id,expected_revision:x.revision})),reason}});},TERMS.enableSignIn)}]:[]),
    ] as BulkAction[];
  };
  const enabledStatus=fullAccess&&!admin?'Enabled':'Active';
  const accountState=(i:Row)=>{const a=accounts[i.id];return i.disabled?'Disabled':a&&!a.accepted_at?(a.invite_open?'Invited':a.invite_expires_at?'Invitation expired':'No active invitation'):enabledStatus;};
  const testAccountAction=(i:Row):RowAction=>({label:'Change test account status',icon:'edit',form:true,run:()=>formDialog('Change test account status','',form=>{
    const test=check('Test account',i.is_test===true),reason=area('Reason');
    reason.input.required=true;form.append(test.wrap,reason.wrap);
    return async()=>{await command('account.test_classification',{is_test:test.input.checked,reason:reason.input.value} satisfies AccountTestClassification,i.id,i.revision);await refresh();};
  })});
  const accountActions=(i:Row):RowAction[]=>{const a=accounts[i.id],who=String(i.display_name),acts:RowAction[]=[];
    const link=(kind:string,title:string,said:string)=>async()=>{const r=await command(kind,{reason:said},i.id);await refresh();linkDialog(title,who,r);};
    if(a&&!i.disabled&&!a.accepted_at){
      acts.push({label:a.invite_open?'Resend invitation':'New invitation link',icon:'send',run:link('account.resend','Invitation link','New invitation link')});
      if(a.invite_open)acts.push({label:'Revoke invitation',icon:'close',danger:true,armed:true,run:async()=>{await command('account.revoke_invite',{reason:'Invitation revoked'},i.id);await refresh();notify('Invitation revoked. The link no longer works.');}});}
    if(a&&!i.disabled&&a.accepted_at)acts.push({label:'Password reset link',icon:'lock',run:link('account.reset_link','Password reset link','Password reset link')});
    if(!i.disabled&&(!a||a.accepted_at))acts.push({label:'End all sessions and calendar link',icon:'logout',danger:true,armed:true,run:async()=>{const r=await command('account.end_sessions',{reason:'Ended all sessions'},i.id);notify((r.ended?`${who} was signed out everywhere (${plural(r.ended,'session')}).`:`${who} had no open sessions.`)+(r.calendar_links_ended?' Their calendar link stopped too.':''));}});
    return acts;};
  const orderedIdentities=orderSignInIdentities(identities,accounts);
  const people=()=>dataTable<Row>({id:'access',noun:['person','people'],rows:orderedIdentities,rowId:i=>i.id,searchLabel:'Search people with access',searchPlaceholder:admin?'Name or sign-in':'Name',
    defaults:{sort:['status','asc']},
    empty:[emptySpec.title,emptySpec.description],
    emptyIcon:'people',
    emptyAction:emptySpec.actionLabel==='Invite person'?()=>withIcon(button('Invite person',openInvite,'primary'),'plus')
      :emptySpec.actionLabel==='Add institutional sign-in'?()=>withIcon(formButton('Add institutional sign-in',institutionalSignIn,'primary'),'plus')
      :undefined,
    bulk:fullAccess?accessActions:undefined,
    columns:[
      {key:'name',label:'Person',text:i=>signInPersonText(i,accounts[i.id]),sort:i=>String(i.display_name||''),cell:i=>el('span',{},el('strong',{},i.display_name),admin&&i.is_test?el('small',{class:'muted'},' · Test account'):null)},
      ...(admin?[{key:'issuer',label:'Signs in with',text:(i:Row)=>signInDetailsText(i,accounts[i.id]),facet:(i:Row)=>accounts[i.id]?'Sign-in name':String(i.issuer||''),
        cell:(i:Row)=>signInCell(i,accounts[i.id])}]:[]),
      {key:'roles',label:'Access roles',text:i=>rolesOf(i).map((b:Row)=>roleLabel(b.role)+' '+grantState(b)).join(' '),facet:i=>rolesOf(i).length?rolesOf(i).map((b:Row)=>roleLabel(b.role)):fullAccess?['No current role']:[],sort:i=>rolesOf(i).length,
        cell:i=>el('div',{class:'tag-row'},...rolesOf(i).map((b:Row)=>el('span',{class:'role-chip duty-slate','data-tip':`From ${formatDate(b.starts_on)}${b.ends_on?' until '+formatDate(lastIncludedDate(b.ends_on))+' (included)':' · no end date'}`},roleLabel(b.role),live(b)?null:el('small',{},' · Scheduled from '+formatDate(b.starts_on)))),rolesOf(i).length?null:el('span',{class:'muted'},fullAccess?'No current role':'—'))},
      {key:'status',label:'Status',text:i=>accountState(i),facet:i=>accountState(i),ordered:[enabledStatus,'Invited','Invitation expired','No active invitation','Disabled'],sort:i=>signInStatusRank(i,accounts[i.id]),cell:i=>{const state=accountState(i),a=accounts[i.id];
        return el('span',{class:'status-dot '+(state===enabledStatus?'on':'off'),'data-tip':a&&!a.accepted_at&&a.invite_expires_at?(a.invite_open?'Link expires ':'Link expired ')+formatDate(a.invite_expires_at,zone()):''},state);}},
      ...(admin?[{key:'last',label:'Last sign-in',text:(i:Row)=>String(i.last_sign_in_at||''),sort:(i:Row)=>String(i.last_sign_in_at||''),cell:(i:Row)=>i.last_sign_in_at?el('span',{},dateUnits([formatDate(i.last_sign_in_at,zone())]),el('small',{class:'muted'},' '+formatTime(i.last_sign_in_at,zone()))):el('span',{class:'muted'},'Never')}]:[]),
    ],
    rowActions:i=>i.id===me.identity_id?[...removeRoles(i),...(admin?[testAccountAction(i)]:[])]:!admin?(i.disabled||!canManageRoles?removeRoles(i):[{label:'Give a role',icon:'plus' as const,form:true,run:()=>giveRole(i)},...removeRoles(i)]):[...(!i.disabled?[{label:'Give a role',icon:'plus' as const,form:true,run:()=>giveRole(i)}]:[]),{label:i.person_id?'Change linked person':'Link to a person',icon:'people' as const,form:true,run:()=>linkPerson(i)},...removeRoles(i),testAccountAction(i),...accountActions(i),...(!i.disabled?[{label:TERMS.disableSignIn,icon:'lock' as const,danger:true,run:()=>confirmAction(TERMS.disableSignIn,'Existing sessions lose access on their next request. You can enable sign-in again later. Cross-department sign-ins need the institutional operator.',async reason=>{await command('identity.disable',{reason},i.id,i.revision);await refresh();},TERMS.disableSignIn)}]
      :[{label:TERMS.enableSignIn,icon:'check' as const,run:()=>confirmAction(TERMS.enableSignIn,'They can sign in again with the access roles they still hold.',async reason=>{await command('identity.enable',{reason},i.id,i.revision);await refresh();},TERMS.enableSignIn)}])]});
  function history(){
    const bindings:Row[]=access.bindings;
    const namesById=new Map(identities.map(i=>[String(i.id),String(i.display_name||'').trim()]));
    const nameOf=(id:string)=>namesById.get(id)||'Institutional identity';
    const idsByName=new Map<string,string[]>();
    for(const id of new Set<string>(bindings.map(b=>b.identity_id))){
      const name=nameOf(id),ids=idsByName.get(name)||[];
      ids.push(id);idsByName.set(name,ids);
    }
    const labels=new Map<string,string>();
    for(const [name,ids] of idsByName){
      ids.sort().forEach((id,i)=>labels.set(id,ids.length===1?name:`${name} · ${accounts[id]?.username||`Sign-in ${i+1}`}`));
    }
    const subject=(b:Row)=>labels.get(b.identity_id)??nameOf(b.identity_id);
    const state=(b:Row)=>b.history_state??'unavailable';
    // People & roles' own words (accountState) for a sign-in not yet accepted; a sign-in this reader cannot see is said plainly.
    const word=(b:Row)=>{const s=state(b),i=identities.find(x=>String(x.id)===String(b.identity_id));
      return s==='pending'&&i?accountState(i):s==='pending'||s==='unavailable'?'Not shown to you':statusLabel(s);};
    // The palette's tones: an open invitation waits (gold); a lapsed one, or a sign-in not shown, is grey.
    const tone=(b:Row)=>{const s=state(b);return s==='pending'?(word(b)==='Invited'?'invited':''):s==='unavailable'?'':s;};
    return dataTable<Row>({id:'access-history',noun:['grant','grants'],rows:bindings,rowId:b=>b.id,searchLabel:'Search access history',searchPlaceholder:'Person or role',defaults:{group:'person'},
      columns:[
        {key:'role',label:'Role',text:b=>roleLabel(b.role),facet:b=>roleLabel(b.role),cell:b=>el('span',{class:'role-chip duty-slate'},roleLabel(b.role))},
        {key:'person',label:'Person',text:subject,facet:subject,cell:subject,group:b=>({key:b.identity_id,label:subject(b)})},
        {key:'from',label:'From',sort:b=>String(b.starts_on),cell:b=>dateUnits([formatDate(b.starts_on)])},
        {key:'until',label:'Last day',sort:b=>String(b.ends_on||'9999'),cell:b=>b.ends_on?dateUnits([formatDate(lastIncludedDate(b.ends_on))]):'No end date'},
        {key:'status',label:'State',facet:word,cell:b=>statusBadge(tone(b),word(b))}]}).root;
  }
  // Access & approvals › People & roles or › Role history (page tabs, PAGE_TABS).
  if(tab==='history'){target.replaceChildren(sectionHead('Role history','',viewOnlyBadge()),el('section',{class:'panel'},history()));return;}
  // One primary CTA when empty (C-03): while no sign-ins exist yet, the empty state carries the primary action.
  target.replaceChildren(sectionHead('People who can sign in','',identities.length?invite:null,onboard,identities.length||access.accounts_enabled?addInstitutional:null,!canManageRoles?viewOnlyBadge():null),el('section',{class:'panel'},modeFailure,people().root));
}
